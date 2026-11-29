"""Wiring: the running bot is the event consumer and a periodic reconcile tick, side by side.

`serve` supervises it: the bot only runs while ODIN is set up and `odin setup` is not running.
Both record what they see in a `HealthState`, which `serve` publishes at `GET /health` (see
`odin.health`).
"""

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from odin.clock import Clock
from odin.config import Config, Env
from odin.engine import Account, SendFailure, dinner_week, reconcile
from odin.events import consume_events
from odin.health import HealthState, start_server, untracked_warnings
from odin.overrides import effective_config, pending_dinner
from odin.signal import SignalAdmin, SignalClient, UnexpectedApiFormat
from odin.store import Store

logger = logging.getLogger(__name__)

TICK_INTERVAL = timedelta(seconds=60)
# How often `serve` checks whether ODIN is set up, or whether the setup changed.
SETUP_CHECK_INTERVAL = timedelta(seconds=30)
SETUP_HINT = "run: podman exec -it odin odin setup"
SETUP_RUNNING = "odin setup is running"
NOT_REGISTERED = "SIGNAL_NUMBER is not registered with the Signal API"
API_UNREACHABLE = "the Signal API is not reachable"
ACCOUNTS_UNREADABLE = "the Signal API lists its accounts in an unexpected format"
# Reasons to wait that `odin setup` cannot fix.
NOT_FOR_SETUP = frozenset({API_UNREACHABLE, ACCOUNTS_UNREADABLE})

# Settings keys under which `odin setup` stores the chosen groups.
FLAT_GROUP_KEY = "flat_group_id"
DINNER_GROUP_KEY = "dinner_group_id"


class Source(StrEnum):
    """Where a group ID came from."""

    ENV = "env var"
    DB = "database"
    UNSET = "not set"


@dataclass(frozen=True)
class GroupSetting:
    id: str | None
    source: Source


@dataclass(frozen=True)
class Resolution:
    """The bot's number and its groups, with where each group ID came from."""

    number: str
    flat: GroupSetting
    dinner: GroupSetting

    @property
    def account(self) -> Account | None:
        """The account to run with; None while a group ID is missing (not set up)."""
        if self.flat.id is None or self.dinner.id is None:
            return None
        return Account(
            number=self.number, flat_group_id=self.flat.id, dinner_group_id=self.dinner.id
        )

    @property
    def missing(self) -> str:
        """Why the account is not complete, e.g. "no flat group chosen"; empty if it is."""
        roles = [
            role
            for role, group in (("flat", self.flat), ("dinner", self.dinner))
            if group.id is None
        ]
        return f"no {' and no '.join(roles)} group chosen" if roles else ""


def resolve_account(env: Env, store: Store | None) -> Resolution:
    """The bot's number and the groups it sends to.

    The one place that decides where the group IDs come from; everything else asks here.
    Each group ID: the env var if set, else the value `odin setup` stored in the database, else
    not set. Without a store (no database yet) only the env vars count.
    """

    def group(env_value: str | None, key: str) -> GroupSetting:
        if env_value is not None:
            return GroupSetting(env_value, Source.ENV)
        stored = store.get_setting(key) if store is not None else None
        if stored is not None:
            return GroupSetting(stored, Source.DB)
        return GroupSetting(None, Source.UNSET)

    return Resolution(
        number=env.signal_number,
        flat=group(env.flat_group_id, FLAT_GROUP_KEY),
        dinner=group(env.dinner_group_id, DINNER_GROUP_KEY),
    )


def readiness(env: Env, store: Store, now: datetime) -> tuple[Account | None, str]:
    """The account to run with, or None and why not. Reads only the database, no Signal."""
    if store.setup_lock_held(now):
        return None, SETUP_RUNNING
    resolution = resolve_account(env, store)
    return resolution.account, resolution.missing


async def serve(
    config: Config,
    store: Store,
    client: SignalClient,
    env: Env,
    clock: Clock,
    stop: asyncio.Event,
    check_interval: timedelta = SETUP_CHECK_INTERVAL,
    tick_interval: timedelta = TICK_INTERVAL,
    admin: SignalAdmin | None = None,
    health: HealthState | None = None,
    health_port: int = 0,
) -> None:
    """Run the bot whenever ODIN is set up, until `stop` is set.

    While it is not set up, or while `odin setup` holds the setup lock, the bot waits and checks
    again every `check_interval`. With `admin`, being set up also means that the number is
    registered with the Signal API (asked before each start; an unreachable API, or an account
    list in a format ODIN cannot read, is waited for the same way). While the bot runs, the
    database check stops it (after the tick in progress) when the lock is taken or the group
    choice changes; then it starts over with the new state.
    So finishing `odin setup` takes effect without a restart.

    With a `health_port`, `GET /health` is served on it, from `health`, while `serve` runs.
    """
    health = health or HealthState()
    health.tick_interval = tick_interval
    server = await _start_health_server(health, clock, health_port)
    stopped = asyncio.create_task(stop.wait())
    waiting = _WaitingLog()
    try:
        while not stop.is_set():
            ready = await _ready_account(env, store, clock.now(), admin)
            if isinstance(ready, str):
                waiting.log(ready)
                health.wait(ready, setup_pending=ready not in NOT_FOR_SETUP)
                await asyncio.wait({stopped}, timeout=check_interval.total_seconds())
                continue
            waiting.reset()
            _log_sources(env, store)
            await _supervise(
                config,
                store,
                client,
                env,
                ready,
                clock,
                stopped,
                check_interval,
                tick_interval,
                health,
            )
    finally:
        stopped.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stopped
        if server is not None:
            server.close()
            await server.wait_closed()


async def _start_health_server(
    health: HealthState, clock: Clock, port: int
) -> asyncio.Server | None:
    """Serve `GET /health` on `port`, if not 0. A port in use is logged; the bot runs anyway."""
    if not port:
        return None
    try:
        return await start_server(health, clock, port)
    except OSError as e:
        # An expected setup error that the message fully explains; a traceback adds nothing.
        logger.error("cannot serve the health endpoint on port %d: %s", port, e)  # noqa: TRY400
        return None


async def _ready_account(
    env: Env, store: Store, now: datetime, admin: SignalAdmin | None
) -> Account | str:
    """The account to run with, or why ODIN is not ready to run.

    `readiness` (database only) first; with `admin`, then whether the number is registered.
    """
    account, reason = readiness(env, store, now)
    if account is None:
        return reason
    if admin is not None:
        problem = await _registration_problem(admin, env.signal_number)
        if problem:
            return problem
    return account


class _WaitingLog:
    """Logs why `serve` waits, once per reason: again only when the reason changes."""

    def __init__(self) -> None:
        self._reason = ""

    def log(self, reason: str) -> None:
        if reason == self._reason:
            return
        if reason == SETUP_RUNNING:
            logger.info("odin setup is running; waiting until it has finished")
        elif reason == API_UNREACHABLE:
            logger.warning("%s; waiting until it is", API_UNREACHABLE)
        elif reason == ACCOUNTS_UNREADABLE:
            logger.warning(
                "%s, so ODIN cannot tell whether SIGNAL_NUMBER is registered; waiting. The "
                "Signal API was probably updated to a version this ODIN release does not "
                "support: update ODIN once a release supports it. Do not register the number "
                "again.",
                ACCOUNTS_UNREADABLE,
            )
        else:
            logger.warning("ODIN is not set up yet (%s) — %s", reason, SETUP_HINT)
        self._reason = reason

    def reset(self) -> None:
        """The bot runs; the next wait is logged whatever its reason."""
        self._reason = ""


async def _registration_problem(admin: SignalAdmin, number: str) -> str:
    """Why `number` cannot be used with the Signal API right now; empty if it can."""
    try:
        accounts = await admin.list_accounts()
    except UnexpectedApiFormat as e:
        logger.debug("%s", e)
        return ACCOUNTS_UNREADABLE
    # Whatever it is, the API is not usable yet; keep waiting rather than crash the wait loop.
    except Exception as e:  # noqa: BLE001
        logger.debug("listing the Signal API's accounts failed: %r", e)
        return API_UNREACHABLE
    return "" if number in accounts else NOT_REGISTERED


async def _supervise(
    config: Config,
    store: Store,
    client: SignalClient,
    env: Env,
    account: Account,
    clock: Clock,
    stopped: asyncio.Task[object],
    check_interval: timedelta,
    tick_interval: timedelta,
    health: HealthState,
) -> None:
    """Run the bot with `account` until shutdown or until the setup state changes."""
    bot_stop = asyncio.Event()
    bot = asyncio.create_task(
        run_bot(config, store, client, account, clock, bot_stop, tick_interval, health)
    )
    try:
        while not bot.done():
            await asyncio.wait(
                {bot, stopped},
                timeout=check_interval.total_seconds(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stopped.done() or bot.done():
                break
            current, reason = readiness(env, store, clock.now())
            if current != account:
                logger.info("setup changed (%s); pausing the bot", reason or "new groups")
                break
    finally:
        bot_stop.set()
        await bot  # finishes the tick in progress; re-raises a failure of the bot


def _log_sources(env: Env, store: Store) -> None:
    resolution = resolve_account(env, store)
    for role, group in (("flat", resolution.flat), ("dinner", resolution.dinner)):
        logger.info("%s group %s (from %s)", role, group.id, group.source)


async def run_bot(
    config: Config,
    store: Store,
    client: SignalClient,
    account: Account,
    clock: Clock,
    stop: asyncio.Event,
    tick_interval: timedelta = TICK_INTERVAL,
    health: HealthState | None = None,
) -> None:
    """Consume events (reactions, commands) and reconcile every `tick_interval` until stopped.

    `config` is the TOML config; each tick, reaction and command use it with the overrides stored
    at that moment (see `odin.overrides`), so a change made via chat applies by the next tick.
    Ticks and commands share the store on one event loop. A tick computes its config once and
    keeps it across the sends it awaits, so a command handled meanwhile cannot change a tick in
    progress; the store writes on either side are sync and never span an await.

    The first tick runs right away. A tick in progress is finished before shutting down, so a
    sent message is always recorded. If the event stream ends or fails, the bot stops with an
    error: a container restart is the simplest way back to a working connection.

    Each tick is recorded in `health`, if given.
    """
    health = health or HealthState(tick_interval=tick_interval)
    health.start_bot(clock.now())
    _log_pending_dinner(config, store, clock)
    consumer = asyncio.create_task(consume_events(client, store, config, account, clock))
    stopped = asyncio.create_task(stop.wait())
    try:
        while True:
            await _tick(config, store, client, account, clock, health)
            done, _ = await asyncio.wait(
                {consumer, stopped},
                timeout=tick_interval.total_seconds(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stopped in done:
                logger.info("shutting down")
                return
            if consumer in done:
                consumer.result()  # re-raises a failure
                raise RuntimeError("the Signal event stream ended")
    finally:
        for task in (consumer, stopped):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _log_pending_dinner(config: Config, store: Store, clock: Clock) -> None:
    """Warn at startup while a new dinner weekday from the config file waits for its week."""
    try:
        pending = pending_dinner(config, store, clock.now())
    except Exception:
        logger.exception("checking for a pending dinner weekday change failed")
        return
    if pending is not None and pending.from_config:
        logger.warning(
            "the config file moves dinner to %s; it takes over at the dinner of %s (%s), "
            "first dinner week under it: %s",
            pending.point,
            pending.after_week,
            pending.switch,
            pending.transition.first_week,
        )


async def _tick(
    config: Config,
    store: Store,
    client: SignalClient,
    account: Account,
    clock: Clock,
    health: HealthState,
) -> None:
    now = clock.now()
    health.start_tick(now)
    failures: list[SendFailure] = []
    try:
        effective = effective_config(config, store, now)
        await reconcile(effective, store, client, account, now, failures)
        warnings = untracked_warnings(store, dinner_week(effective, now))
    except Exception:
        logger.exception("reconcile tick failed; retrying next tick")
        health.end_tick(clock.now(), None, [])
        return
    health.end_tick(clock.now(), failures, warnings)
