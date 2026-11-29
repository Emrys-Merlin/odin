"""The host's auto-update status in `/health`: parsing, results, staleness, the file and env vars.

Staleness is judged by the `last_run` in the file against a fixed `now`, never by the file's
modification time or the real clock.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from odin.auto_update import (
    DEFAULT_MAX_AGE,
    DEFAULT_PATH,
    NOT_KNOWN,
    MalformedStatus,
    Run,
    StatusFile,
    parse,
    report,
)
from odin.config import ConfigError, load_env
from odin.health import HealthState, check, respond

RUN_AT = datetime(2026, 11, 30, 0, 1, 12, tzinfo=UTC)
NOW = RUN_AT + timedelta(hours=10)
STAMP = "2026-11-30T00:01:12Z"
ENV = {
    "SIGNAL_NUMBER": "+491701234567",
    "ODIN_CONFIG": "/config/config.toml",
    "ODIN_DB": "/data/odin.db",
}


def status(result: str = "ok", units: dict[str, str] | None = None, **extra: object) -> bytes:
    """A status file as the host wrapper writes it."""
    doc = {
        "version": 1,
        "last_run": STAMP,
        "result": result,
        "units": units if units is not None else {"odin.service": "false"},
        "invocation": "0123abcd",
        **extra,
    }
    return json.dumps(doc).encode()


def running() -> HealthState:
    state = HealthState(tick_interval=timedelta(seconds=60))
    state.start_bot(NOW)
    state.event_connection(True, NOW)
    state.start_tick(NOW)
    state.end_tick(NOW, [], [])
    return state


# --- parse --------------------------------------------------------------------------------------


def test_parse_reads_what_the_wrapper_writes() -> None:
    run = parse(
        status("rolled_back", {"odin.service": "rolled back", "signal-api.service": "true"})
    )
    assert run == Run(
        RUN_AT, "rolled_back", {"odin.service": "rolled back", "signal-api.service": "true"}
    )


def test_parse_takes_any_utc_offset_and_no_units() -> None:
    run = parse(b'{"last_run": "2026-11-30T01:01:12+01:00", "result": "blocked"}')
    assert run == Run(RUN_AT, "blocked", {})


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xfe",
        b"{not json",
        b"[]",
        b'{"last_run": "2026-11-30T00:01:12Z"}',
        b'{"last_run": "2026-11-30T00:01:12Z", "result": "stale"}',
        b'{"last_run": "2026-11-30T00:01:12Z", "result": "unknown"}',
        b'{"result": "ok"}',
        b'{"last_run": 1764460872, "result": "ok"}',
        b'{"last_run": "yesterday", "result": "ok"}',
        b'{"last_run": "2026-11-30T00:01:12", "result": "ok"}',
        b'{"last_run": "2026-11-30T00:01:12Z", "result": "ok", "units": ["odin.service"]}',
        b'{"last_run": "2026-11-30T00:01:12Z", "result": "ok", "units": {"odin.service": true}}',
    ],
)
def test_parse_rejects_a_malformed_file(data: bytes) -> None:
    with pytest.raises(MalformedStatus):
        parse(data)


# --- report -------------------------------------------------------------------------------------


def test_no_file_is_unknown_without_a_warning() -> None:
    assert report(None, NOW) is NOT_KNOWN
    assert NOT_KNOWN.warning is None
    assert NOT_KNOWN.body() == {"last_run": None, "result": "unknown", "units": {}}


def test_ok_has_no_warning() -> None:
    units = {"odin.service": "true", "signal-api.service": "false"}
    result = report(Run(RUN_AT, "ok", units), NOW)
    assert result.warning is None
    assert result.body() == {"last_run": STAMP, "result": "ok", "units": units}


def test_rolled_back_names_the_units() -> None:
    run = Run(RUN_AT, "rolled_back", {"odin.service": "rolled back", "signal-api.service": "true"})
    result = report(run, NOW)
    assert result.result == "rolled_back"
    assert result.warning == f"podman auto-update at {STAMP} rolled back: odin.service"


def test_failed_names_the_units_that_did_not_end_well() -> None:
    units = {"signal-api.service": "failed", "odin.service": "false", "x.service": "rolled back"}
    result = report(Run(RUN_AT, "failed", units), NOW)
    assert result.result == "failed"
    assert result.warning == (
        f"podman auto-update at {STAMP} failed: signal-api.service, x.service"
    )


def test_failed_outright_has_no_units() -> None:
    result = report(Run(RUN_AT, "failed", {}), NOW)
    assert result.warning == f"podman auto-update at {STAMP} failed"


def test_blocked() -> None:
    result = report(Run(RUN_AT, "blocked", {}), NOW)
    assert result.result == "blocked"
    assert result.warning == f"podman auto-update at {STAMP} was blocked before it ran"


def test_stale_after_the_max_age_whatever_the_result() -> None:
    run = Run(RUN_AT, "ok", {"odin.service": "false"})
    assert report(run, RUN_AT + DEFAULT_MAX_AGE).result == "ok"
    result = report(run, RUN_AT + DEFAULT_MAX_AGE + timedelta(seconds=1))
    assert result.result == "stale"
    assert result.warning == f"podman auto-update has not run for 48 h (last run {STAMP}: ok)"
    assert result.body() == {"last_run": STAMP, "result": "stale", "units": run.units}


def test_stale_uses_the_given_max_age() -> None:
    run = Run(RUN_AT, "failed", {})
    result = report(run, RUN_AT + timedelta(hours=7), timedelta(hours=6))
    assert result.result == "stale"
    assert result.warning == f"podman auto-update has not run for 7 h (last run {STAMP}: failed)"


# --- the file -----------------------------------------------------------------------------------


def test_status_file_reads_the_file_on_each_report(tmp_path: Path) -> None:
    path = tmp_path / "auto-update.json"
    file = StatusFile(path)
    assert file.report(NOW) is NOT_KNOWN
    path.write_bytes(status("ok"))
    assert file.report(NOW).result == "ok"
    path.write_bytes(status("blocked", {}))
    assert file.report(NOW).result == "blocked"


def test_a_missing_file_logs_only_at_debug_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="odin.auto_update")
    file = StatusFile(tmp_path / "auto-update.json")
    file.report(NOW)
    file.report(NOW)
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


def test_a_malformed_file_is_unknown_and_logs_a_warning_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "auto-update.json"
    path.write_bytes(b"{not json")
    file = StatusFile(path)
    assert file.report(NOW) is NOT_KNOWN
    assert file.report(NOW) is NOT_KNOWN
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "cannot read auto-update status" in warnings[0].getMessage()
    # Fixed, then broken again: logged again.
    path.write_bytes(status("ok"))
    assert file.report(NOW).result == "ok"
    path.write_bytes(b"{not json")
    file.report(NOW)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_an_oversized_or_unreadable_file_is_unknown(tmp_path: Path) -> None:
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (64 * 1024 + 1))
    assert StatusFile(big).report(NOW) is NOT_KNOWN
    assert StatusFile(tmp_path).report(NOW) is NOT_KNOWN  # a directory


# --- /health ------------------------------------------------------------------------------------


@pytest.mark.parametrize("result", ["rolled_back", "failed", "blocked"])
def test_a_bad_result_is_a_warning_never_down(result: str) -> None:
    auto_update = report(Run(RUN_AT, result, {}), NOW)
    health = check(running(), NOW, auto_update)
    assert health.up
    assert health.warnings == [auto_update.warning]
    assert health.body()["auto_update"] == {"last_run": STAMP, "result": result, "units": {}}


def test_stale_is_a_warning_too() -> None:
    auto_update = report(Run(RUN_AT, "ok", {}), RUN_AT + timedelta(days=3))
    health = check(running(), NOW, auto_update)
    assert health.up
    assert health.warnings == [auto_update.warning]


def test_the_warning_comes_after_the_bots_own() -> None:
    state = running()
    state.end_tick(
        NOW, [], ["flat_ask for week 2026-12-06 sent, but its reactions cannot be counted"]
    )
    auto_update = report(Run(RUN_AT, "blocked", {}), NOW)
    assert check(state, NOW, auto_update).warnings == [
        "flat_ask for week 2026-12-06 sent, but its reactions cannot be counted",
        auto_update.warning,
    ]


def test_reported_while_odin_waits() -> None:
    state = HealthState()
    state.wait("no flat group chosen", setup_pending=True)
    auto_update = report(Run(RUN_AT, "failed", {}), NOW)
    health = check(state, NOW, auto_update)
    assert not health.up
    assert health.warnings == [auto_update.warning]
    assert health.body()["auto_update"] == {"last_run": STAMP, "result": "failed", "units": {}}


def test_without_a_status_file_the_key_says_unknown() -> None:
    health = check(running(), NOW)
    assert health.warnings == []
    assert health.body()["auto_update"] == {"last_run": None, "result": "unknown", "units": {}}


def test_respond_reads_the_status_file(tmp_path: Path) -> None:
    path = tmp_path / "auto-update.json"
    path.write_bytes(
        status("rolled_back", {"odin.service": "rolled back", "signal-api.service": "false"})
    )
    state = running()
    state.auto_update = StatusFile(path)
    response = respond(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n", state, NOW)
    assert response.status == 200
    assert response.body["auto_update"] == {
        "last_run": STAMP,
        "result": "rolled_back",
        "units": {"odin.service": "rolled back", "signal-api.service": "false"},
    }
    assert response.body["warnings"] == [f"podman auto-update at {STAMP} rolled back: odin.service"]


def test_the_documented_keyword_is_in_the_encoded_body(tmp_path: Path) -> None:
    """Keyword monitors look for `"result": "ok"` (docs: Monitor ODIN)."""
    path = tmp_path / "auto-update.json"
    path.write_bytes(status("ok"))
    state = running()
    state.auto_update = StatusFile(path)
    encoded = respond(b"GET /health HTTP/1.1\r\n\r\n", state, NOW).encode()
    assert b'"result": "ok"' in encoded
    path.write_bytes(status("failed", {}))
    encoded = respond(b"GET /health HTTP/1.1\r\n\r\n", state, NOW).encode()
    assert b'"result": "ok"' not in encoded


# --- env vars -----------------------------------------------------------------------------------


def test_env_defaults() -> None:
    env = load_env(ENV)
    assert env.auto_update_status == DEFAULT_PATH == Path("/host-status/auto-update.json")
    assert env.auto_update_max_age == DEFAULT_MAX_AGE == timedelta(hours=48)


def test_env_overrides() -> None:
    env = load_env(
        {**ENV, "ODIN_AUTO_UPDATE_STATUS": "/elsewhere/s.json", "ODIN_AUTO_UPDATE_MAX_AGE": " 72 "}
    )
    assert env.auto_update_status == Path("/elsewhere/s.json")
    assert env.auto_update_max_age == timedelta(hours=72)


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "2d"])
def test_max_age_must_be_whole_hours(value: str) -> None:
    with pytest.raises(ConfigError, match="ODIN_AUTO_UPDATE_MAX_AGE"):
        load_env({**ENV, "ODIN_AUTO_UPDATE_MAX_AGE": value})
