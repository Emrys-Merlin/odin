"""The `odin` command: run the bot, set it up, list its groups, check the config or its health."""

import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys
from collections.abc import Mapping, Sequence

import httpx

import odin
from odin.app import SETUP_HINT, Source, resolve_account, serve
from odin.auto_update import StatusFile
from odin.clock import Clock, SystemClock
from odin.config import (
    ConfigError,
    Settings,
    load_health_port,
    load_settings,
    load_signal_env,
)
from odin.engine import upcoming_actions
from odin.health import PATH as HEALTH_PATH
from odin.health import HealthState
from odin.overrides import config_dinner_change
from odin.setup import REDO_STEPS, SetupOptions, run_setup, setup_status
from odin.signal import RestSignalClient, SignalApiError
from odin.store import Store
from odin.terminal import ConsoleTerminal, Terminal

logger = logging.getLogger("odin")

DEFAULT_LOG_LEVEL = "INFO"
HEALTH_TIMEOUT = 10  # seconds; below Podman's default health check timeout of 30 s


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    terminal: Terminal | None = None,
) -> int:
    """Entry point; returns the exit code. Defaults: `sys.argv`, the process env, the real clock,
    the console."""
    environ = os.environ if environ is None else environ
    clock = clock or SystemClock()
    terminal = terminal or ConsoleTerminal()
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "setup" and args.status and (args.pin or args.redo):
        parser.error("setup --status cannot be combined with other options")
    try:
        _setup_logging(environ)
        match args.command:
            case "run":
                asyncio.run(_run(load_settings(environ), clock))
            case "setup":
                # The wizard talks to the operator; per-request HTTP logs would drown that.
                logging.getLogger("httpx").setLevel(logging.WARNING)
                return asyncio.run(_setup(load_settings(environ), clock, terminal, args))
            case "list-groups":
                asyncio.run(_list_groups(environ))
            case "check-config":
                _check_config(load_settings(environ), clock)
            case "health":
                # Podman keeps the output of its health check; the request log is noise there.
                logging.getLogger("httpx").setLevel(logging.WARNING)
                return _health(environ, args.setup_ok)
    except ConfigError as e:
        print(f"odin: configuration error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run `odin setup` again to continue.", file=sys.stderr)
        return 130
    except (httpx.HTTPError, sqlite3.Error, SignalApiError) as e:
        print(f"odin: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="odin",
        description="Odin 🍽️ — a Signal bot for the weekly open Sunday dinner.",
        epilog="Configured by env vars: SIGNAL_NUMBER, SIGNAL_API_URL, ODIN_CONFIG, ODIN_DB, "
        "ODIN_LOG_LEVEL, ODIN_HEALTH_PORT, ODIN_AUTO_UPDATE_STATUS, ODIN_AUTO_UPDATE_MAX_AGE. "
        "The group IDs are stored in the database by odin setup; "
        "FLAT_GROUP_ID and DINNER_GROUP_ID optionally override them.",
    )
    parser.add_argument("--version", action="version", version=odin.__version__)
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    commands.add_parser(
        "run",
        help="run the bot until SIGTERM or SIGINT; waits while ODIN is not set up",
    )
    setup = commands.add_parser(
        "setup",
        help="interactive setup: register the number, set PIN and profile, choose the groups; "
        "resumes where it stopped",
    )
    setup.add_argument(
        "--status",
        action="store_true",
        help="only show which steps are done, change nothing; exit code 0 when fully set up",
    )
    setup.add_argument(
        "--pin",
        action="store_true",
        help="enter an own PIN instead of a generated one; also sets a new PIN if one is set",
    )
    setup.add_argument(
        "--redo",
        action="append",
        choices=REDO_STEPS,
        default=[],
        metavar="STEP",
        help=f"repeat a finished step ({', '.join(REDO_STEPS)}); can be given several times",
    )
    commands.add_parser(
        "list-groups",
        help="print the Signal groups the bot is in, with their IDs (for debugging, or for "
        "the FLAT_GROUP_ID / DINNER_GROUP_ID overrides); "
        "needs only SIGNAL_NUMBER and SIGNAL_API_URL",
    )
    commands.add_parser(
        "check-config",
        help="validate the config file and env vars and print the next scheduled actions",
    )
    health = commands.add_parser(
        "health",
        help="ask the running bot whether it is healthy (GET /health on ODIN_HEALTH_PORT); "
        "exit code 0 when it is up, 1 when it is down or does not answer",
    )
    health.add_argument(
        "--setup-ok",
        action="store_true",
        help="also exit with 0 while ODIN only waits for odin setup (the container health "
        "check, so that a first start before odin setup counts as started)",
    )
    return parser


def _setup_logging(environ: Mapping[str, str]) -> None:
    level = environ.get("ODIN_LOG_LEVEL", "").strip().upper() or DEFAULT_LOG_LEVEL
    if level not in logging.getLevelNamesMapping():
        raise ConfigError(
            f"ODIN_LOG_LEVEL must be a log level (DEBUG, INFO, WARNING, ERROR), got {level!r}"
        )
    logging.basicConfig(
        stream=sys.stdout,
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


async def _run(settings: Settings, clock: Clock) -> None:
    env = settings.env
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    health = HealthState(auto_update=StatusFile(env.auto_update_status, env.auto_update_max_age))
    client = RestSignalClient(
        env.signal_api_url,
        env.signal_number,
        on_connection=lambda up: health.event_connection(up, clock.now()),
    )
    try:
        with Store(env.db_path) as store:
            logger.info("Odin 🍽️ starting (Signal API %s)", env.signal_api_url)
            await serve(
                settings.config,
                store,
                client,
                env,
                clock,
                stop,
                admin=client,
                health=health,
                health_port=env.health_port,
            )
    finally:
        await client.aclose()


async def _setup(
    settings: Settings, clock: Clock, terminal: Terminal, args: argparse.Namespace
) -> int:
    env = settings.env
    client = RestSignalClient(env.signal_api_url, env.signal_number)
    try:
        if args.status:
            # Read the database if it exists; never create it here.
            if not env.db_path.exists():
                return await setup_status(client, None, settings.config, env, terminal, clock)
            with Store(env.db_path) as store:
                return await setup_status(client, store, settings.config, env, terminal, clock)
        options = SetupOptions(own_pin=args.pin, redo=frozenset(args.redo))
        with Store(env.db_path) as store:
            return await run_setup(client, store, settings.config, env, terminal, clock, options)
    finally:
        await client.aclose()


async def _list_groups(environ: Mapping[str, str]) -> None:
    signal_env = load_signal_env(environ)
    client = RestSignalClient(signal_env.signal_api_url, signal_env.signal_number)
    try:
        groups = await client.list_groups()
    finally:
        await client.aclose()
    if not groups:
        print("The bot is not a member of any group.")
    for group in sorted(groups, key=lambda g: g.name.casefold()):
        print(f"{group.name}\t{group.id}")


def _check_config(settings: Settings, clock: Clock) -> None:
    config = settings.config
    env = settings.env
    # Read the stored group IDs if the database exists; never create it here.
    dinner_change = None
    if env.db_path.exists():
        with Store(env.db_path) as store:
            resolution = resolve_account(env, store)
            dinner_change = config_dinner_change(config, store)
    else:
        resolution = resolve_account(env, None)
    print(f"Config OK: {env.config_path}")
    print(f"Number:       {resolution.number}")
    for label, group in (("Flat group:  ", resolution.flat), ("Dinner group:", resolution.dinner)):
        value = f"{group.id} (from {group.source})" if group.source is not Source.UNSET else "-"
        print(f"{label} {value}")
    print(f"Database:     {env.db_path}")
    print(f"Timezone:     {config.timezone.key}")
    print(f"Emoji:        {config.emoji}")
    print(f"Cook emoji:   {config.cook_emoji}")
    senders = len(config.commands.direct_senders)
    notice = "on" if config.commands.direct_notice else "off"
    direct = f"{senders} allowed sender(s), notice to the flat group {notice}" if senders else "off"
    print(f"DM commands:  {direct}")
    if resolution.account is None:
        print(f"Not set up yet ({resolution.missing}) — {SETUP_HINT}")
    if dinner_change is not None:
        old, new = dinner_change
        print(
            f"Dinner weekday change pending: {old} → {new}. It never takes over in the middle of"
            " a running dinner week: the bot switches at that week's dinner, or at once between"
            " weeks."
        )
    print()
    print("Next scheduled actions:")
    for action in upcoming_actions(config, clock.now()):
        at = action.at.astimezone(config.timezone)
        print(f"  {at:%a %Y-%m-%d %H:%M}  {action.step.label} ({action.note})")


def _health(environ: Mapping[str, str], setup_ok: bool) -> int:
    """Print the bot's health; 0 when it is up (or, with `setup_ok`, waits for setup)."""
    port = load_health_port(environ)
    if port == 0:
        print("odin: the health endpoint is off (ODIN_HEALTH_PORT=0)", file=sys.stderr)
        return 1
    url = f"http://localhost:{port}{HEALTH_PATH}"
    try:
        # No proxy from the environment: the bot is on this host.
        response = httpx.get(url, timeout=HEALTH_TIMEOUT, trust_env=False)
        body = response.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"odin: no answer from {url}: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if not isinstance(body, dict):
        print(f"odin: unexpected answer from {url}: {response.text[:200]}", file=sys.stderr)
        return 1
    status = body.get("status", "unknown")
    print(f"{status} (HTTP {response.status_code}, version {body.get('version', '?')})")
    for reason in body.get("reasons", []):
        print(f"  down: {reason}")
    for warning in body.get("warnings", []):
        print(f"  warning: {warning}")
    if response.status_code == 200 and status == "up":
        return 0
    if setup_ok and response.status_code == 503 and body.get("setup_pending") is True:
        print("  (waits for odin setup; counts as healthy with --setup-ok)")
        return 0
    return 1
