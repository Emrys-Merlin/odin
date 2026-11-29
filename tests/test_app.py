import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from helpers import local, ms

from odin.app import (
    ACCOUNTS_UNREADABLE,
    DINNER_GROUP_KEY,
    FLAT_GROUP_KEY,
    TICK_INTERVAL,
    GroupSetting,
    Source,
    _ready_account,
    _WaitingLog,
    readiness,
    resolve_account,
    run_bot,
    serve,
)
from odin.cli import main
from odin.clock import FixedClock
from odin.config import load_config, load_env
from odin.engine import Account, upcoming_actions
from odin.signal import (
    FakeSignalAdmin,
    FakeSignalClient,
    GroupMessage,
    ReactionEvent,
    UnexpectedApiFormat,
)
from odin.store import Action, MessageKind, Store

EXAMPLE = Path(__file__).parent.parent / "config.example.toml"
CONFIG = load_config(EXAMPLE)

ENV = {
    "SIGNAL_NUMBER": "+491701234567",
    "FLAT_GROUP_ID": "group.ZmxhdA==",
    "DINNER_GROUP_ID": "group.ZGlubmVy",
    "SIGNAL_API_URL": "http://signal:8080",
    "ODIN_CONFIG": str(EXAMPLE),
    "ODIN_DB": "/data/odin.db",
}
NO_GROUPS = {k: v for k, v in ENV.items() if not k.endswith("_GROUP_ID")}
_account = resolve_account(load_env(ENV), None).account
assert _account is not None
ACCOUNT = _account
ANNA = "+4915100000001"

# Dinner on Sunday 2026-10-11; flat ask on Tuesday 2026-10-06 18:00.
WEEK = date(2026, 10, 11)


@asynccontextmanager
async def running_bot(
    store: Store,
    client: FakeSignalClient,
    clock: FixedClock,
    tick_interval: timedelta = timedelta(0),
) -> AsyncIterator[None]:
    """Run `run_bot` in the background for the body of the `async with`; stop it on exit."""
    stop = asyncio.Event()
    bot = asyncio.create_task(
        run_bot(CONFIG, store, client, ACCOUNT, clock, stop, tick_interval=tick_interval)
    )
    try:
        yield
    finally:
        stop.set()
        await bot


async def until(condition: Callable[[], bool]) -> None:
    """Let other tasks run until `condition` holds; no real time passes."""
    for _ in range(1_000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


# --- group IDs: env, then database, then not set up ----------------------------------------------


def test_resolve_account_from_env() -> None:
    assert (
        Account(
            number="+491701234567", flat_group_id="group.ZmxhdA==", dinner_group_id="group.ZGlubmVy"
        )
        == ACCOUNT
    )


def test_resolve_account_from_the_database(store: Store) -> None:
    env = load_env(NO_GROUPS)
    store.set_setting(FLAT_GROUP_KEY, "group.db-flat=")
    store.set_setting(DINNER_GROUP_KEY, "group.db-dinner=")
    resolution = resolve_account(env, store)
    assert resolution.flat == GroupSetting("group.db-flat=", Source.DB)
    assert resolution.dinner == GroupSetting("group.db-dinner=", Source.DB)
    assert resolution.account == Account(ACCOUNT.number, "group.db-flat=", "group.db-dinner=")


def test_env_overrides_the_database_per_group(store: Store) -> None:
    env = load_env({**NO_GROUPS, "DINNER_GROUP_ID": "group.env-dinner="})
    store.set_setting(FLAT_GROUP_KEY, "group.db-flat=")
    store.set_setting(DINNER_GROUP_KEY, "group.db-dinner=")
    resolution = resolve_account(env, store)
    assert resolution.flat == GroupSetting("group.db-flat=", Source.DB)
    assert resolution.dinner == GroupSetting("group.env-dinner=", Source.ENV)


def test_not_set_up(store: Store) -> None:
    env = load_env(NO_GROUPS)
    resolution = resolve_account(env, store)
    assert resolution.account is None
    assert resolution.flat == GroupSetting(None, Source.UNSET)
    assert resolution.missing == "no flat and no dinner group chosen"

    store.set_setting(FLAT_GROUP_KEY, "group.db-flat=")
    resolution = resolve_account(env, store)
    assert resolution.account is None
    assert resolution.missing == "no dinner group chosen"


def test_readiness_waits_for_the_setup_lock(store: Store) -> None:
    env = load_env(ENV)
    now = local(6, 12)
    assert readiness(env, store, now) == (ACCOUNT, "")
    token = store.acquire_setup_lock(now)
    assert token is not None
    assert readiness(env, store, now) == (None, "odin setup is running")
    store.release_setup_lock(token)
    assert readiness(env, store, now) == (ACCOUNT, "")


def test_ready_account_combines_the_database_and_the_signal_api(store: Store) -> None:
    env = load_env(ENV)
    now = local(6, 12)
    admin = FakeSignalAdmin(number=ACCOUNT.number)
    admin.script(
        "list_accounts",
        ConnectionError("down"),
        UnexpectedApiFormat("GET /v1/accounts", "a list of objects with keys aci"),
    )

    async def scenario() -> list[Account | str]:
        return [
            await _ready_account(env, store, now, None),
            await _ready_account(env, store, now, admin),
            await _ready_account(env, store, now, admin),
            await _ready_account(env, store, now, admin),
            await _ready_account(load_env(NO_GROUPS), store, now, admin),
        ]

    assert asyncio.run(scenario()) == [
        ACCOUNT,
        "the Signal API is not reachable",
        "the Signal API lists its accounts in an unexpected format",
        "SIGNAL_NUMBER is not registered with the Signal API",
        "no flat and no dinner group chosen",
    ]


def test_waiting_log_logs_once_per_reason(caplog: pytest.LogCaptureFixture) -> None:
    waiting = _WaitingLog()
    with caplog.at_level("INFO", logger="odin"):
        waiting.log("odin setup is running")
        waiting.log("odin setup is running")
        waiting.log("no dinner group chosen")
        waiting.reset()
        waiting.log("no dinner group chosen")
    assert [r.getMessage() for r in caplog.records] == [
        "odin setup is running; waiting until it has finished",
        "ODIN is not set up yet (no dinner group chosen) — run: podman exec -it odin odin setup",
        "ODIN is not set up yet (no dinner group chosen) — run: podman exec -it odin odin setup",
    ]


def test_waiting_log_does_not_send_an_unreadable_account_list_to_odin_setup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    waiting = _WaitingLog()
    with caplog.at_level("INFO", logger="odin"):
        waiting.log(ACCOUNTS_UNREADABLE)
        waiting.log(ACCOUNTS_UNREADABLE)
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage().startswith(
        "the Signal API lists its accounts in an unexpected format, so ODIN cannot tell"
    )
    assert "Do not register the number again" in record.getMessage()
    assert "odin setup" not in record.getMessage()


# --- run_bot ------------------------------------------------------------------------------------


def test_one_tick_sends_the_flat_ask_and_shuts_down(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))

    async def scenario() -> None:
        async with running_bot(store, client, clock, tick_interval=TICK_INTERVAL):
            await until(lambda: len(client.sent) == 1)

    asyncio.run(scenario())

    [sent] = client.sent
    assert sent.group_id == ACCOUNT.flat_group_id
    assert sent.text.startswith("Findet am Sonntag das offene Abendessen statt?")
    assert "Mittwoch 18:00 mit 👍" in sent.text
    assert store.has_action(WEEK, Action.FLAT_ASK)


def test_reactions_are_consumed_while_ticking(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))

    async def scenario() -> None:
        async with running_bot(store, client, clock):
            await until(lambda: len(client.sent) == 1)
            poll = store.tracked_message(WEEK, MessageKind.FLAT_POLL)
            assert poll is not None
            client.inject(
                ReactionEvent(
                    emoji="👍",
                    reactor=ANNA,
                    target_author=poll.author,
                    target_timestamp=poll.timestamp,
                    group_id=poll.group_id,
                    is_remove=False,
                    timestamp=ms(local(6, 20)),
                )
            )
            await until(lambda: len(store.reactions_for(poll)) == 1)

            clock.set(local(7, 18))
            await until(lambda: len(client.sent) == 2)

    asyncio.run(scenario())

    announcement = client.sent[1]
    assert announcement.group_id == ACCOUNT.dinner_group_id
    assert announcement.text.startswith("Diesen Sonntag gibt es offenes Abendessen!")
    assert store.has_action(WEEK, Action.ANNOUNCEMENT)


def test_commands_are_answered_while_ticking(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 12))  # nothing due

    def message(text: str, group_id: str) -> GroupMessage:
        return GroupMessage(ANNA, "Anna", text, group_id, ms(clock.now()))

    async def scenario() -> None:
        async with running_bot(store, client, clock):
            client.inject(message("/help", ACCOUNT.dinner_group_id))
            client.inject(message("/help", ACCOUNT.flat_group_id))
            await until(lambda: len(client.sent) == 1)
            for _ in range(50):
                await asyncio.sleep(0)

    asyncio.run(scenario())

    [reply] = client.sent
    assert reply.group_id == ACCOUNT.flat_group_id
    assert reply.text.startswith("Das kann ich:")


def test_overrides_apply_without_a_restart(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))

    async def scenario() -> None:
        async with running_bot(store, client, clock):
            await until(lambda: len(client.sent) == 1)  # flat ask
            poll = store.tracked_message(WEEK, MessageKind.FLAT_POLL)
            assert poll is not None

            # Mid-week, via chat: the flat deadline moves from Wednesday to Thursday 18:00.
            store.set_override("schedule.flat_deadline", "thu 18:00", "Tim", clock.now())

            # Wednesday 18:30: only the nudge (Wed 12:00) is due; no decision yet.
            clock.set(local(7, 18, 30))
            await until(lambda: len(client.sent) == 2)
            for _ in range(50):
                await asyncio.sleep(0)
            assert len(client.sent) == 2
            assert not store.has_action(WEEK, Action.CANCELLATION)

            # A confirmation after the TOML deadline still counts under the new one.
            client.inject(
                ReactionEvent(
                    emoji="👍",
                    reactor=ANNA,
                    target_author=poll.author,
                    target_timestamp=poll.timestamp,
                    group_id=poll.group_id,
                    is_remove=False,
                    timestamp=ms(local(7, 19)),
                )
            )
            await until(lambda: len(store.reactions_for(poll)) == 1)

            clock.set(local(8, 18))
            await until(lambda: len(client.sent) == 3)

    asyncio.run(scenario())

    assert client.sent[1].text.startswith("Bisher hat noch niemand")
    assert client.sent[2].group_id == ACCOUNT.dinner_group_id
    assert store.action_time(WEEK, Action.ANNOUNCEMENT) == local(8, 18)


def test_a_failing_tick_does_not_stop_the_bot(store: Store) -> None:
    class FailOnce(FakeSignalClient):
        failed = False

        async def send_group_message(self, group_id: str, text: str) -> int:
            if not self.failed:
                self.failed = True
                raise ConnectionError("signal-cli-rest-api unreachable")
            return await super().send_group_message(group_id, text)

    client = FailOnce(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))

    async def scenario() -> None:
        async with running_bot(store, client, clock):
            await until(lambda: len(client.sent) == 1)

    asyncio.run(scenario())
    assert client.failed
    [sent] = client.sent
    assert sent.group_id == ACCOUNT.flat_group_id
    assert sent.text.startswith("Findet am Sonntag das offene Abendessen statt?")
    assert store.has_action(WEEK, Action.FLAT_ASK)


def test_a_tick_whose_reconcile_raises_is_logged_and_the_bot_keeps_running(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = 0

    async def reconcile(*args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr("odin.app.reconcile", reconcile)
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))

    async def scenario() -> None:
        async with running_bot(store, client, clock):
            await until(lambda: calls >= 2)  # ticked again after the failure

    with caplog.at_level("ERROR", logger="odin"):
        asyncio.run(scenario())
    [failure] = [r for r in caplog.records if "reconcile tick failed" in r.getMessage()]
    assert failure.exc_info is not None
    assert str(failure.exc_info[1]) == "boom"


def test_the_bot_fails_when_the_event_stream_ends(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 12))  # nothing due
    client.close()

    with pytest.raises(RuntimeError, match="event stream ended"):
        asyncio.run(run_bot(CONFIG, store, client, ACCOUNT, clock, asyncio.Event()))


# --- serve: run only while set up -----------------------------------------------------------------

FAST: dict[str, Any] = {"check_interval": timedelta(0), "tick_interval": timedelta(0)}


def test_serve_waits_until_set_up_and_then_starts_without_restart(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    env = load_env(NO_GROUPS)
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 18, 5))  # the flat ask is due

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(serve(CONFIG, store, client, env, clock, stop, **FAST))
        await until(lambda: "not set up yet" in caplog.text)
        for _ in range(20):
            await asyncio.sleep(0)
        assert client.sent == []

        store.set_setting(FLAT_GROUP_KEY, "group.flat=")  # what odin setup will do
        store.set_setting(DINNER_GROUP_KEY, "group.dinner=")
        await until(lambda: len(client.sent) == 1)
        stop.set()
        await task

    with caplog.at_level("INFO", logger="odin"):
        asyncio.run(scenario())

    assert client.sent[0].group_id == "group.flat="
    waiting = [r.getMessage() for r in caplog.records if "not set up yet" in r.getMessage()]
    assert waiting == [
        "ODIN is not set up yet (no flat and no dinner group chosen)"
        " — run: podman exec -it odin odin setup"
    ]  # logged once, not on every check
    assert "flat group group.flat= (from database)" in caplog.text


def test_serve_pauses_while_setup_runs(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    env = load_env(ENV)
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 12))  # nothing due yet

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(serve(CONFIG, store, client, env, clock, stop, **FAST))
        await until(lambda: "flat group" in caplog.text)  # the bot is running
        token = store.acquire_setup_lock(clock.now())
        assert token is not None
        await until(lambda: "odin setup is running" in caplog.text)

        clock.set(local(6, 18, 5))  # the flat ask becomes due while setup runs
        store.refresh_setup_lock(token, clock.now())
        for _ in range(50):
            await asyncio.sleep(0)
        assert client.sent == []

        store.release_setup_lock(token)
        await until(lambda: len(client.sent) == 1)
        stop.set()
        await task

    with caplog.at_level("INFO", logger="odin"):
        asyncio.run(scenario())
    assert client.sent[0].group_id == ACCOUNT.flat_group_id


def test_serve_picks_up_a_new_group_choice(store: Store) -> None:
    env = load_env(NO_GROUPS)
    store.set_setting(FLAT_GROUP_KEY, "group.old-flat=")
    store.set_setting(DINNER_GROUP_KEY, "group.dinner=")
    client = FakeSignalClient(number=ACCOUNT.number)
    clock = FixedClock(local(6, 12))

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(serve(CONFIG, store, client, env, clock, stop, **FAST))
        for _ in range(20):
            await asyncio.sleep(0)
        store.set_setting(FLAT_GROUP_KEY, "group.new-flat=")
        for _ in range(20):
            await asyncio.sleep(0)
        clock.set(local(6, 18, 5))
        await until(lambda: len(client.sent) == 1)
        stop.set()
        await task

    asyncio.run(scenario())
    assert client.sent[0].group_id == "group.new-flat="


def test_serve_waits_until_the_number_is_registered(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    env = load_env(ENV)
    admin = FakeSignalAdmin(number=ACCOUNT.number)
    admin.script("list_accounts", ConnectionError("signal-cli-rest-api is starting"))
    clock = FixedClock(local(6, 18, 5))  # the flat ask is due

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            serve(CONFIG, store, admin, env, clock, stop, **FAST, admin=admin)
        )
        await until(lambda: "SIGNAL_NUMBER is not registered" in caplog.text)
        assert admin.sent == []
        admin.accounts.append(ACCOUNT.number)  # what odin setup will do
        await until(lambda: len(admin.sent) == 1)
        stop.set()
        await task

    with caplog.at_level("INFO", logger="odin"):
        asyncio.run(scenario())
    assert "the Signal API is not reachable; waiting until it is" in caplog.text
    assert (
        "ODIN is not set up yet (SIGNAL_NUMBER is not registered with the Signal API)"
        " — run: podman exec -it odin odin setup"
    ) in caplog.text


def test_serve_waits_while_the_account_list_is_unreadable(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    env = load_env(ENV)
    admin = FakeSignalAdmin(number=ACCOUNT.number, accounts=[ACCOUNT.number])
    unreadable = UnexpectedApiFormat("GET /v1/accounts", "a list of objects with keys aci")
    admin.script("list_accounts", unreadable, unreadable)
    clock = FixedClock(local(6, 18, 5))  # the flat ask is due

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            serve(CONFIG, store, admin, env, clock, stop, **FAST, admin=admin)
        )
        await until(lambda: len(admin.sent) == 1)  # readable again: the bot runs
        stop.set()
        await task

    with caplog.at_level("DEBUG", logger="odin"):
        asyncio.run(scenario())
    assert len(admin.calls_to("list_accounts")) >= 3
    assert caplog.text.count("lists its accounts in an unexpected format, so ODIN") == 1
    assert "GET /v1/accounts: unexpected response format" in caplog.text  # the shape, at debug
    assert "ODIN is not set up yet" not in caplog.text


def test_serve_stops_while_waiting(store: Store) -> None:
    env = load_env(NO_GROUPS)
    stop = asyncio.Event()
    stop.set()
    client = FakeSignalClient(number=ACCOUNT.number)
    asyncio.run(serve(CONFIG, store, client, env, FixedClock(local(6, 12)), stop))
    assert client.sent == []


def test_serve_fails_when_the_event_stream_ends(store: Store) -> None:
    client = FakeSignalClient(number=ACCOUNT.number)
    client.close()
    env = load_env(ENV)
    with pytest.raises(RuntimeError, match="event stream ended"):
        asyncio.run(
            serve(CONFIG, store, client, env, FixedClock(local(6, 12)), asyncio.Event(), **FAST)
        )


# --- upcoming_actions ---------------------------------------------------------------------------


def test_upcoming_actions_mid_week() -> None:
    upcoming = upcoming_actions(CONFIG, local(7, 13))  # Wednesday, after the nudge
    assert [(u.step.label, u.at) for u in upcoming] == [
        ("announcement / cancellation", local(7, 18)),
        ("tally", local(9, 14)),
        ("flat ask", local(13, 18)),
        ("nudge", local(14, 12)),
    ]


def test_upcoming_actions_include_one_due_right_now() -> None:
    assert upcoming_actions(CONFIG, local(6, 18))[0].step.label == "flat ask"


# --- CLI ----------------------------------------------------------------------------------------


def test_check_config_with_the_example_config(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["check-config"], ENV, FixedClock(local(3, 12)))
    out = capsys.readouterr().out
    assert code == 0
    assert f"Config OK: {EXAMPLE}" in out
    assert "Flat group:   group.ZmxhdA== (from env var)" in out
    assert "Dinner group: group.ZGlubmVy (from env var)" in out
    assert "DM commands:  off" in out
    lines = out.split("Next scheduled actions:\n")[1].splitlines()
    assert lines == [
        "  Tue 2026-10-06 18:00  flat ask (flat group)",
        "  Wed 2026-10-07 12:00  nudge (flat group, only if nobody confirmed)",
        "  Wed 2026-10-07 18:00  announcement / cancellation (dinner group)",
        "  Fri 2026-10-09 14:00  tally (flat group, only if dinner is on)",
    ]


def check_config_with_senders(tmp_path: Path, senders: str, notice: str = "true") -> int:
    """`odin check-config` with the example config, `direct_senders` and `direct_notice` set."""
    text = EXAMPLE.read_text().replace("direct_senders = []", f"direct_senders = {senders}")
    config = tmp_path / "config.toml"
    config.write_text(text.replace("direct_notice = true", f"direct_notice = {notice}"))
    return main(["check-config"], {**ENV, "ODIN_CONFIG": str(config)}, FixedClock(local(3, 12)))


def test_check_config_shows_direct_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_config_with_senders(tmp_path, '["+4915100000001"]', notice="false") == 0
    out = capsys.readouterr().out
    assert "DM commands:  1 allowed sender(s), notice to the flat group off" in out


def test_check_config_rejects_an_invalid_direct_sender(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_config_with_senders(tmp_path, '["Tim"]') == 2
    assert "commands.direct_senders" in capsys.readouterr().err


def test_check_config_shows_where_group_ids_come_from(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "odin.db"
    with Store(db) as store:
        store.set_setting(FLAT_GROUP_KEY, "group.db-flat=")
        store.set_setting(DINNER_GROUP_KEY, "group.db-dinner=")
    env = {**NO_GROUPS, "ODIN_DB": str(db), "DINNER_GROUP_ID": "group.env-dinner="}
    assert main(["check-config"], env, FixedClock(local(3, 12))) == 0
    out = capsys.readouterr().out
    assert "Flat group:   group.db-flat= (from database)" in out
    assert "Dinner group: group.env-dinner= (from env var)" in out
    assert "Not set up" not in out


def test_check_config_mentions_a_pending_dinner_weekday_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "odin.db"
    with Store(db) as store:
        # The weeks run on Monday, but the config file says Sunday.
        store.set_applied_dinner("mon 18:00", date(2026, 10, 12))
    assert main(["check-config"], {**ENV, "ODIN_DB": str(db)}, FixedClock(local(6, 12))) == 0
    out = capsys.readouterr().out
    assert "Dinner weekday change pending: mon 18:00 → sun 18:00." in out


def test_check_config_without_a_dinner_weekday_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "odin.db"
    with Store(db) as store:
        store.set_applied_dinner("sun 18:00")
    assert main(["check-config"], {**ENV, "ODIN_DB": str(db)}, FixedClock(local(6, 12))) == 0
    assert "Dinner weekday change" not in capsys.readouterr().out


def test_run_bot_warns_about_a_waiting_toml_weekday_change(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    # The week of Mon 12. runs on Monday; the config file moved dinner to Sunday meanwhile.
    store.set_applied_dinner("mon 18:00", date(2026, 10, 12))
    client = FakeSignalClient(number=ACCOUNT.number)

    async def scenario() -> None:
        stop = asyncio.Event()
        stop.set()  # one tick, then stop
        await run_bot(CONFIG, store, client, ACCOUNT, FixedClock(local(6, 12)), stop)

    with caplog.at_level("WARNING", logger="odin"):
        asyncio.run(scenario())
    assert (
        "the config file moves dinner to sun 18:00; it takes over at the dinner of 2026-10-12"
    ) in caplog.text


def test_check_config_reports_not_set_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "odin.db"
    env = {**NO_GROUPS, "ODIN_DB": str(db)}
    assert main(["check-config"], env, FixedClock(local(3, 12))) == 0
    out = capsys.readouterr().out
    assert "Flat group:   -" in out
    assert (
        "Not set up yet (no flat and no dinner group chosen) — run: podman exec -it odin odin setup"
    ) in out
    assert "Next scheduled actions:" in out
    assert not db.exists()  # check-config never creates the database


def test_check_config_reports_a_missing_env_var(capsys: pytest.CaptureFixture[str]) -> None:
    env = {k: v for k, v in ENV.items() if k != "ODIN_DB"}
    assert main(["check-config"], env) == 2
    assert "ODIN_DB" in capsys.readouterr().err


def test_check_config_reports_a_bad_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text('emoji = ""\n')
    assert main(["check-config"], {**ENV, "ODIN_CONFIG": str(path)}) == 2
    assert "emoji" in capsys.readouterr().err


def test_invalid_log_level(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check-config"], {**ENV, "ODIN_LOG_LEVEL": "chatty"}) == 2
    assert "ODIN_LOG_LEVEL" in capsys.readouterr().err


def test_list_groups_needs_only_the_signal_env(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list-groups"], {}) == 2
    assert "SIGNAL_NUMBER" in capsys.readouterr().err


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit:
        main([], ENV)
    assert exit.value.code == 2
