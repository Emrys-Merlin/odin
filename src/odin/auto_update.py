"""The last `podman auto-update` on the host, as `GET /health` reports it under `auto_update`.

ODIN runs in a container and cannot see the host's systemd units. A wrapper around the host's
`podman auto-update` (`deploy/systemd/odin-auto-update-status`) writes the result of each run
to a small JSON file, which the container gets as a read-only bind mount:

    {"version": 1, "last_run": "2026-11-30T00:01:12Z", "result": "rolled_back",
     "units": {"odin.service": "rolled back", "signal-api.service": "false"}}

`result` is `ok`, `rolled_back`, `failed` or `blocked` (the update did not run: the step before
it, the snapshot, failed). ODIN adds `stale` when `last_run` is older than the allowed age (the
timer no longer runs) and `unknown` when there is no readable file (a setup without the
wrapper). Anything but `ok` and `unknown` is a **warning** in `/health`; it never makes ODIN
`down`: a failed update leaves the running containers as they were, and a `down` would fail
Podman's own health check.

Reading the file is local and small, so `/health` stays cheap and never calls out.
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from odin.clock import to_utc

logger = logging.getLogger(__name__)

# The path inside the container (ODIN_AUTO_UPDATE_STATUS) and the age after which the last run
# is `stale` (ODIN_AUTO_UPDATE_MAX_AGE): two nights of podman-auto-update.timer.
DEFAULT_PATH = Path("/host-status/auto-update.json")
DEFAULT_MAX_AGE = timedelta(hours=48)

OK = "ok"
ROLLED_BACK = "rolled_back"
FAILED = "failed"
BLOCKED = "blocked"
STALE = "stale"
UNKNOWN = "unknown"
# The results the host writes; STALE and UNKNOWN are ODIN's own.
RECORDED = frozenset({OK, ROLLED_BACK, FAILED, BLOCKED})

# The file is a few hundred bytes; anything much larger is not ours.
_MAX_BYTES = 64 * 1024


class MalformedStatus(ValueError):
    """The status file is not what the host wrapper writes."""


@dataclass(frozen=True)
class Run:
    """One run of `podman auto-update`, as the host recorded it."""

    last_run: datetime  # UTC
    result: str  # one of RECORDED
    units: dict[str, str] = field(default_factory=dict)  # unit -> podman's "Updated" value


@dataclass(frozen=True)
class Report:
    """The `auto_update` key of `/health`, and its warning, if any."""

    result: str
    last_run: datetime | None = None
    units: dict[str, str] = field(default_factory=dict)
    warning: str | None = None

    def body(self) -> dict[str, object]:
        return {
            "last_run": _timestamp(self.last_run) if self.last_run is not None else None,
            "result": self.result,
            "units": dict(self.units),
        }


NOT_KNOWN = Report(UNKNOWN)


def parse(data: bytes) -> Run:
    """The run recorded in `data`; MalformedStatus if it is not a status file."""
    try:
        doc = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise MalformedStatus(f"not JSON ({type(e).__name__})") from e
    if not isinstance(doc, dict):
        raise MalformedStatus("not a JSON object")
    result = doc.get("result")
    if result not in RECORDED:
        raise MalformedStatus(f"unknown result {result!r}")
    last_run = doc.get("last_run")
    if not isinstance(last_run, str):
        raise MalformedStatus("no last_run")
    try:
        moment = to_utc(datetime.fromisoformat(last_run))
    except ValueError as e:
        raise MalformedStatus(f"last_run is not a time with a time zone: {last_run!r}") from e
    units = doc.get("units", {})
    if not isinstance(units, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in units.items()
    ):
        raise MalformedStatus("units is not an object of strings")
    return Run(moment, result, units)


def report(run: Run | None, now: datetime, max_age: timedelta = DEFAULT_MAX_AGE) -> Report:
    """What `/health` says about `run` at `now`."""
    if run is None:
        return NOT_KNOWN
    at = _timestamp(run.last_run)
    if now - run.last_run > max_age:
        hours = int((now - run.last_run).total_seconds() // 3600)
        warning = f"podman auto-update has not run for {hours} h (last run {at}: {run.result})"
        return Report(STALE, run.last_run, run.units, warning)
    match run.result:
        case "rolled_back":
            warning = f"podman auto-update at {at} rolled back{_units(run, 'rolled back')}"
        case "failed":
            failed = [unit for unit, value in run.units.items() if value not in _FINE]
            warning = f"podman auto-update at {at} failed{_list(failed)}"
        case "blocked":
            warning = f"podman auto-update at {at} was blocked before it ran"
        case _:
            warning = None
    return Report(run.result, run.last_run, run.units, warning)


class StatusFile:
    """The status file at `path`, read on each `report`.

    A missing, unreadable or malformed file reads as `unknown`. Each new problem is logged once
    (a missing file only at DEBUG: that is a setup without the wrapper), not on every request.
    """

    def __init__(self, path: Path = DEFAULT_PATH, max_age: timedelta = DEFAULT_MAX_AGE) -> None:
        self.path = path
        self.max_age = max_age
        self._problem: str | None = None

    def read(self) -> Run | None:
        try:
            with self.path.open("rb") as f:
                data = f.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise MalformedStatus("larger than 64 KiB")
            run = parse(data)
        except FileNotFoundError:
            self._note(logging.DEBUG, "no auto-update status file at %s", self.path)
            return None
        except (OSError, MalformedStatus) as e:
            self._note(logging.WARNING, "cannot read auto-update status %s: %s", self.path, e)
            return None
        self._problem = None
        return run

    def report(self, now: datetime) -> Report:
        return report(self.read(), now, self.max_age)

    def _note(self, level: int, message: str, *args: object) -> None:
        problem = message % args
        if problem != self._problem:
            logger.log(level, "%s", problem)
            self._problem = problem


# podman's "Updated" values of a unit that is fine after the run.
_FINE = frozenset({"true", "false"})


def _units(run: Run, value: str) -> str:
    return _list([unit for unit, v in run.units.items() if v == value])


def _list(units: list[str]) -> str:
    return f": {', '.join(sorted(units))}" if units else ""


def _timestamp(moment: datetime) -> str:
    return to_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")
