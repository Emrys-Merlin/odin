"""Settings: a TOML config file (schedule, emoji, templates, …) plus env vars (deployment values).

Everything is validated at load time, so a bad config fails on startup instead of on Tuesday at
18:00. All settings objects are frozen.
"""

import datetime as dt
import os
import re
import string
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from odin.auto_update import DEFAULT_MAX_AGE as DEFAULT_AUTO_UPDATE_MAX_AGE
from odin.auto_update import DEFAULT_PATH as DEFAULT_AUTO_UPDATE_STATUS
from odin.cycle import SchedulePoint, TemplateName


class ConfigError(ValueError):
    """The config file or the environment is invalid."""


# --- Env ----------------------------------------------------------------------------------------

DEFAULT_SIGNAL_API_URL = "http://localhost:8080"
DEFAULT_HEALTH_PORT = 8081
_E164 = re.compile(r"\+[1-9]\d{6,14}")


def is_e164(number: str) -> bool:
    """Whether ``number`` is a phone number in E.164 format (``+49…``)."""
    return _E164.fullmatch(number) is not None


@dataclass(frozen=True)
class Env:
    """Deployment-specific values from environment variables.

    The group IDs are optional overrides; normally `odin setup` stores them in the database.
    """

    signal_number: str
    flat_group_id: str | None
    dinner_group_id: str | None
    signal_api_url: str
    config_path: Path
    db_path: Path
    health_port: int  # 0: no health endpoint
    # The host's `podman auto-update` status file, and when its last run counts as stale.
    auto_update_status: Path = DEFAULT_AUTO_UPDATE_STATUS
    auto_update_max_age: dt.timedelta = DEFAULT_AUTO_UPDATE_MAX_AGE


@dataclass(frozen=True)
class SignalEnv:
    """The env vars needed to talk to the Signal API, and nothing else."""

    signal_number: str
    signal_api_url: str


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"environment variable {name} is not set")
    return value


def _optional(environ: Mapping[str, str], name: str) -> str | None:
    return environ.get(name, "").strip() or None


def load_signal_env(environ: Mapping[str, str]) -> SignalEnv:
    signal_number = _required(environ, "SIGNAL_NUMBER")
    if not is_e164(signal_number):
        raise ConfigError(f"SIGNAL_NUMBER must be in E.164 format (+49…), got {signal_number!r}")

    signal_api_url = environ.get("SIGNAL_API_URL", "").strip() or DEFAULT_SIGNAL_API_URL
    url = urlparse(signal_api_url)
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ConfigError(f"SIGNAL_API_URL must be an http(s) URL, got {signal_api_url!r}")

    return SignalEnv(signal_number=signal_number, signal_api_url=signal_api_url.rstrip("/"))


def load_health_port(environ: Mapping[str, str]) -> int:
    """`ODIN_HEALTH_PORT`: the port of `GET /health`, 0 for none. Default 8081."""
    value = environ.get("ODIN_HEALTH_PORT", "").strip()
    if not value:
        return DEFAULT_HEALTH_PORT
    if not value.isdigit() or int(value) > 65535:
        raise ConfigError(f"ODIN_HEALTH_PORT must be a port number (0 for none), got {value!r}")
    return int(value)


def load_auto_update_max_age(environ: Mapping[str, str]) -> dt.timedelta:
    """`ODIN_AUTO_UPDATE_MAX_AGE`: hours after which the last auto-update is stale. Default 48."""
    value = environ.get("ODIN_AUTO_UPDATE_MAX_AGE", "").strip()
    if not value:
        return DEFAULT_AUTO_UPDATE_MAX_AGE
    if not value.isdigit() or int(value) == 0:
        raise ConfigError(
            f"ODIN_AUTO_UPDATE_MAX_AGE must be a whole number of hours > 0, got {value!r}"
        )
    return dt.timedelta(hours=int(value))


def load_env(environ: Mapping[str, str]) -> Env:
    signal = load_signal_env(environ)
    return Env(
        signal_number=signal.signal_number,
        flat_group_id=_optional(environ, "FLAT_GROUP_ID"),
        dinner_group_id=_optional(environ, "DINNER_GROUP_ID"),
        signal_api_url=signal.signal_api_url,
        config_path=Path(_required(environ, "ODIN_CONFIG")),
        db_path=Path(_required(environ, "ODIN_DB")),
        health_port=load_health_port(environ),
        auto_update_status=Path(
            _optional(environ, "ODIN_AUTO_UPDATE_STATUS") or DEFAULT_AUTO_UPDATE_STATUS
        ),
        auto_update_max_age=load_auto_update_max_age(environ),
    )


# --- Schedule -----------------------------------------------------------------------------------

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MINUTES_PER_WEEK = 7 * 24 * 60


@dataclass(frozen=True)
class WeeklyTime:
    """A point in the week, in the configured timezone. `weekday` is 0 = Monday … 6 = Sunday."""

    weekday: int
    time: dt.time

    def minutes_before(self, other: WeeklyTime) -> int:
        """How many minutes this point lies before `other`, going back at most one week."""
        mine = self.weekday * 24 * 60 + self.time.hour * 60 + self.time.minute
        theirs = other.weekday * 24 * 60 + other.time.hour * 60 + other.time.minute
        return (theirs - mine) % _MINUTES_PER_WEEK

    def __str__(self) -> str:
        return f"{_WEEKDAYS[self.weekday][:3]} {self.time:%H:%M}"


@dataclass(frozen=True)
class Schedule:
    """The weekly cycle. Every point belongs to the week that ends with `dinner`."""

    flat_ask: WeeklyTime
    # The nudge keeps its time while disabled, so it can be enabled again (via chat) without one.
    nudge_time: WeeklyTime
    nudge_enabled: bool
    flat_deadline: WeeklyTime  # also when the dinner group is told (announcement/cancellation)
    rsvp_by: WeeklyTime
    tally: WeeklyTime
    cook: WeeklyTime
    dinner: WeeklyTime

    @property
    def nudge(self) -> WeeklyTime | None:
        """When the nudge is sent; None if it is disabled."""
        return self.nudge_time if self.nudge_enabled else None

    def time_of(self, point: SchedulePoint) -> WeeklyTime:
        """The time of `point`; the nudge's even while it is disabled."""
        return getattr(self, point.attr)


_DEFAULT_SCHEDULE: dict[SchedulePoint, tuple[str, str]] = {
    SchedulePoint.FLAT_ASK: ("tue", "18:00"),
    SchedulePoint.NUDGE: ("wed", "12:00"),
    SchedulePoint.FLAT_DEADLINE: ("wed", "18:00"),
    SchedulePoint.RSVP_BY: ("fri", "14:00"),
    SchedulePoint.TALLY: ("fri", "14:00"),
    SchedulePoint.COOK: ("sun", "17:00"),
    SchedulePoint.DINNER: ("sun", "18:00"),
}


def _parse_weekday(value: object, where: str) -> int:
    if isinstance(value, str):
        name = value.strip().lower()
        for i, full in enumerate(_WEEKDAYS):
            if name in (full, full[:3]):
                return i
    raise ConfigError(f"{where}: unknown weekday {value!r} (use mon, tue, … or monday, …)")


def _parse_time(value: object, where: str) -> dt.time:
    if isinstance(value, dt.time):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"\d{1,2}:\d{2}", value.strip()):
        hour, minute = (int(part) for part in value.strip().split(":"))
        try:
            parsed = dt.time(hour, minute)
        except ValueError:
            raise ConfigError(f"{where}: invalid time {value!r}") from None
    else:
        raise ConfigError(f'{where}: invalid time {value!r} (use "HH:MM")')
    if parsed.second or parsed.microsecond:
        raise ConfigError(f"{where}: times must be whole minutes, got {value!r}")
    return parsed


def _parse_weekly_time(
    raw: object, default: tuple[str, str], where: str, *, can_disable: bool = False
) -> tuple[WeeklyTime, bool]:
    """The point and whether it is enabled (always True unless `can_disable`)."""
    table = _table(raw, where)
    allowed = {"weekday", "time"} | ({"enabled"} if can_disable else set())
    _reject_unknown(table, allowed, where)
    enabled = table.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled: must be true or false, got {enabled!r}")
    point = WeeklyTime(
        weekday=_parse_weekday(table.get("weekday", default[0]), f"{where}.weekday"),
        time=_parse_time(table.get("time", default[1]), f"{where}.time"),
    )
    return point, enabled


def _parse_schedule(raw: object) -> Schedule:
    table = _table(raw, "schedule")
    _reject_unknown(table, set(map(str, _DEFAULT_SCHEDULE)), "schedule")
    points: dict[str, WeeklyTime] = {}
    nudge_enabled = True
    for name, default in _DEFAULT_SCHEDULE.items():
        can_disable = name is SchedulePoint.NUDGE
        point, enabled = _parse_weekly_time(
            table.get(name), default, f"schedule.{name}", can_disable=can_disable
        )
        points[name.attr] = point
        if can_disable:
            nudge_enabled = enabled
    schedule = Schedule(**points, nudge_enabled=nudge_enabled)
    _check_order(schedule)
    return schedule


def _check_order(s: Schedule) -> None:
    """The points must follow each other within the week that ends with dinner.

    A disabled nudge is not checked. Raises ConfigError naming the first broken rule.
    """
    dinner = s.dinner

    def before(a: WeeklyTime, b: WeeklyTime) -> bool:
        return a.minutes_before(dinner) > b.minutes_before(dinner)

    def not_after(a: WeeklyTime, b: WeeklyTime) -> bool:
        return a.minutes_before(dinner) >= b.minutes_before(dinner)

    rules: list[tuple[SchedulePoint, SchedulePoint, bool]] = [
        (SchedulePoint.FLAT_ASK, SchedulePoint.FLAT_DEADLINE, before(s.flat_ask, s.flat_deadline)),
        (SchedulePoint.FLAT_DEADLINE, SchedulePoint.RSVP_BY, not_after(s.flat_deadline, s.rsvp_by)),
        (SchedulePoint.FLAT_DEADLINE, SchedulePoint.TALLY, before(s.flat_deadline, s.tally)),
        (SchedulePoint.TALLY, SchedulePoint.DINNER, before(s.tally, dinner)),
        (SchedulePoint.FLAT_DEADLINE, SchedulePoint.COOK, before(s.flat_deadline, s.cook)),
    ]
    if s.nudge is not None:
        rules += [
            (SchedulePoint.FLAT_ASK, SchedulePoint.NUDGE, before(s.flat_ask, s.nudge_time)),
            (
                SchedulePoint.NUDGE,
                SchedulePoint.FLAT_DEADLINE,
                before(s.nudge_time, s.flat_deadline),
            ),
        ]
    for first, second, ok in rules:
        if not ok:
            raise ConfigError(
                f"schedule: {first} ({s.time_of(first)}) must come before {second} "
                f"({s.time_of(second)}) in the week leading up to dinner ({dinner})"
            )


# --- Templates ----------------------------------------------------------------------------------

# Weekday names for the `*_day_de` / `*_day_en` placeholders, 0 = Monday. A fixed table rather
# than the locale, so the texts don't depend on the system the bot runs on.
WEEKDAYS_DE = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
WEEKDAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Placeholders every template may use. Times are rendered as "HH:MM"; each time has a German and
# an English weekday name next to it, so the texts stay right when the schedule changes. The flat
# ask has only the weekday ("jeden Dienstag" in flat_test).
COMMON_PLACEHOLDERS = frozenset(
    {
        "emoji",
        "cook_emoji",
        "flat_ask_day_de",
        "flat_ask_day_en",
        "deadline",
        "deadline_day_de",
        "deadline_day_en",
        "rsvp_by",
        "rsvp_by_day_de",
        "rsvp_by_day_en",
        "cook_time",
        "cook_day_de",
        "cook_day_en",
        "dinner_time",
        "dinner_day_de",
        "dinner_day_en",
    }
)

# Placeholders of the cancellation of a week dropped by a dinner weekday change: the date of the
# dropped dinner and of the first dinner on the new weekday, as "DD.MM.".
DROPPED_PLACEHOLDERS = frozenset({"dropped_date", "first_date"})

# Template name -> placeholders it may use. Templates have no defaults: texts live in the config.
TEMPLATE_PLACEHOLDERS: dict[TemplateName, frozenset[str]] = {
    TemplateName.FLAT_ASK: COMMON_PLACEHOLDERS,  # flat group, German
    TemplateName.NUDGE: COMMON_PLACEHOLDERS,  # flat group, German
    TemplateName.CANCELLATION: COMMON_PLACEHOLDERS,  # dinner group, bilingual
    # dinner group, bilingual; the cancellation of a week dropped by a dinner weekday change
    TemplateName.WEEKDAY_CHANGE_CANCELLATION: COMMON_PLACEHOLDERS | DROPPED_PLACEHOLDERS,
    TemplateName.ANNOUNCEMENT: COMMON_PLACEHOLDERS,  # dinner group, bilingual
    TemplateName.TALLY: COMMON_PLACEHOLDERS | {"count", "cooks"},  # flat group, German
    TemplateName.INTRODUCTION: COMMON_PLACEHOLDERS,  # dinner group, bilingual; via /introduce
    # dinner group, bilingual; once when a /hiatus takes effect
    TemplateName.HIATUS: COMMON_PLACEHOLDERS,
    TemplateName.HELLO: COMMON_PLACEHOLDERS,  # direct message to the operator during `odin setup`
    # flat group, optional test at the end of `odin setup`
    TemplateName.FLAT_TEST: COMMON_PLACEHOLDERS,
}


def dropped_placeholder_values(week: dt.date) -> dict[str, str]:
    """Values for DROPPED_PLACEHOLDERS when dinner week `week` is dropped: the next week is the
    first one run on the new weekday (see `odin.engine.transition`)."""
    return {
        "dropped_date": f"{week:%d.%m.}",
        "first_date": f"{week + dt.timedelta(weeks=1):%d.%m.}",
    }


# Optional templates: None while not set, so that a config written before one existed keeps
# working. One in `TEMPLATE_FALLBACKS` uses its fallback's text meanwhile; one without a fallback
# is not sent at all (`/introduce` asks for a text first).
OPTIONAL_TEMPLATES = frozenset(
    {TemplateName.WEEKDAY_CHANGE_CANCELLATION, TemplateName.INTRODUCTION, TemplateName.HIATUS}
)
# Optional template -> the template used while it is not set. The fallback's placeholders must be
# a subset of the template's. The hiatus notice falls back to the cancellation: that is at least
# true for the running week, and the engine leaves it out when the dinner group has had that
# week's cancellation already.
TEMPLATE_FALLBACKS = {
    TemplateName.WEEKDAY_CHANGE_CANCELLATION: TemplateName.CANCELLATION,
    TemplateName.HIATUS: TemplateName.CANCELLATION,
}


class TemplateProblem(StrEnum):
    """What `Template.parse` found wrong with a text."""

    MALFORMED = "malformed"  # unbalanced braces
    UNKNOWN_PLACEHOLDER = "unknown_placeholder"
    PLACEHOLDER_SPEC = "placeholder_spec"  # a format spec or conversion such as {count:3} or {x!r}


class TemplateError(ConfigError):
    """An invalid template text: the kind of problem, and the placeholder it is about (if any)."""

    def __init__(self, problem: TemplateProblem, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.problem = problem
        self.field = field


@dataclass(frozen=True)
class Template:
    """A message text with `{placeholder}`s, checked against the allowed set at load time."""

    text: str
    placeholders: frozenset[str]  # the placeholders `text` actually uses

    @classmethod
    def parse(cls, text: str, allowed: frozenset[str], where: str) -> Template:
        """Raises TemplateError on malformed braces, an unknown placeholder or a format spec."""
        used: set[str] = set()
        try:
            parsed = list(string.Formatter().parse(text))
        except ValueError as e:
            raise TemplateError(
                TemplateProblem.MALFORMED,
                f"{where}: malformed template ({e}); write {{{{ for a literal {{",
            ) from None
        for _, field, spec, conversion in parsed:
            if field is None:
                continue
            if field not in allowed:
                raise TemplateError(
                    TemplateProblem.UNKNOWN_PLACEHOLDER,
                    f"{where}: unknown placeholder {{{field}}}; allowed: "
                    + ", ".join(f"{{{name}}}" for name in sorted(allowed)),
                    field,
                )
            if spec or conversion:
                raise TemplateError(
                    TemplateProblem.PLACEHOLDER_SPEC,
                    f"{where}: placeholder {{{field}}} must not have a format spec",
                    field,
                )
            used.add(field)
        return cls(text=text, placeholders=frozenset(used))

    def render(self, **values: object) -> str:
        missing = self.placeholders - values.keys()
        if missing:
            raise KeyError(f"missing template values: {', '.join(sorted(missing))}")
        return self.text.format_map(values)


@dataclass(frozen=True)
class Templates:
    flat_ask: Template
    nudge: Template
    cancellation: Template
    announcement: Template
    tally: Template
    hello: Template
    flat_test: Template
    # Optional (see `OPTIONAL_TEMPLATES`): None while not set.
    weekday_change_cancellation: Template | None = None
    hiatus: Template | None = None
    introduction: Template | None = None

    def find(self, name: TemplateName) -> Template | None:
        """Template `name`, or its fallback while an optional template is not set; None for an
        optional template without a fallback that is not set."""
        template = getattr(self, name)
        if template is None and name in TEMPLATE_FALLBACKS:
            return getattr(self, TEMPLATE_FALLBACKS[name])
        return template

    def get(self, name: TemplateName) -> Template:
        """Like `find`, but raises LookupError for an optional template that is not set."""
        template = self.find(name)
        if template is None:
            raise LookupError(f"template {name} is not set")
        return template

    def is_set(self, name: TemplateName) -> bool:
        """Whether template `name` has a text of its own (always true for a required one)."""
        return getattr(self, name) is not None


def _parse_templates(raw: object) -> Templates:
    table = _table(raw, "templates")
    _reject_unknown(table, set(TEMPLATE_PLACEHOLDERS), "templates")
    parsed: dict[str, Template] = {}
    for name, allowed in TEMPLATE_PLACEHOLDERS.items():
        where = f"templates.{name}"
        text = table.get(name)
        if text is None and name in OPTIONAL_TEMPLATES:
            continue
        if not isinstance(text, str) or not text.strip():
            raise ConfigError(f"{where}: missing or empty message text")
        parsed[name] = Template.parse(text.strip(), allowed, where)
    return Templates(**parsed)


# --- Profile ------------------------------------------------------------------------------------

DEFAULT_PROFILE_NAME = "Odin 🍽️"


@dataclass(frozen=True)
class Profile:
    """ODIN's Signal profile, applied by `odin setup`."""

    name: str
    avatar: Path | None  # an image file; relative paths are resolved against the config's dir
    about: str | None = None  # None leaves Signal's about text as it is; "" clears it


def _parse_profile(raw: object, base_dir: Path) -> Profile:
    table = _table(raw, "profile")
    _reject_unknown(table, {"name", "avatar", "about"}, "profile")
    name = table.get("name", DEFAULT_PROFILE_NAME)
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"profile.name: must be a non-empty string, got {name!r}")
    about = table.get("about")
    if about is not None:
        if not isinstance(about, str):
            raise ConfigError(f"profile.about: must be a string, got {about!r}")
        about = about.strip()
    avatar = table.get("avatar")
    if avatar is None:
        return Profile(name=name.strip(), avatar=None, about=about)
    if not isinstance(avatar, str) or not avatar.strip():
        raise ConfigError(f"profile.avatar: must be a file path, got {avatar!r}")
    path = base_dir / avatar.strip()
    if not path.is_file():
        raise ConfigError(f"profile.avatar: no such file {path}")
    return Profile(name=name.strip(), avatar=path, about=about)


# --- Commands -----------------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class Commands:
    """Who may send chat commands to ODIN in a direct message (see `odin.events`)."""

    # Phone numbers (E.164) and ACI UUIDs (lower case). Empty: direct messages are ignored.
    direct_senders: frozenset[str] = frozenset()
    # Whether a command that changed something from a direct message is told to the flat group.
    direct_notice: bool = True

    def allows(self, *ids: str | None) -> bool:
        """Whether any of a sender's IDs (number, UUID) is on the list."""
        return any(id is not None and id.lower() in self.direct_senders for id in ids)


def _parse_commands(raw: object) -> Commands:
    table = _table(raw, "commands")
    _reject_unknown(table, {"direct_senders", "direct_notice"}, "commands")
    senders = table.get("direct_senders", [])
    if not isinstance(senders, list):
        raise ConfigError(f"commands.direct_senders: must be a list, got {senders!r}")
    for sender in senders:
        if not (isinstance(sender, str) and (is_e164(sender) or _UUID.fullmatch(sender.lower()))):
            raise ConfigError(
                "commands.direct_senders: each entry must be a phone number in E.164 format "
                f"(+49…) or a Signal UUID, got {sender!r}"
            )
    notice = table.get("direct_notice", True)
    if not isinstance(notice, bool):
        raise ConfigError(f"commands.direct_notice: must be true or false, got {notice!r}")
    return Commands(
        direct_senders=frozenset(sender.lower() for sender in senders), direct_notice=notice
    )


# --- Decision -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """What the dinner group is told at the decision (the flat deadline)."""

    # Whether the dinner group gets the cancellation when dinner does not take place: no
    # confirmation, a skip date, a dropped week or a hiatus without a template of their own.
    # A cancellation via /cancel (or a hiatus that cancels the running week) is always posted.
    cancellation: bool = True


def _parse_decision(raw: object) -> Decision:
    table = _table(raw, "decision")
    _reject_unknown(table, {"cancellation"}, "decision")
    cancellation = table.get("cancellation", True)
    if not isinstance(cancellation, bool):
        raise ConfigError(f"decision.cancellation: must be true or false, got {cancellation!r}")
    return Decision(cancellation=cancellation)


# --- Config -------------------------------------------------------------------------------------

DEFAULT_TIMEZONE = "Europe/Berlin"
DEFAULT_EMOJI = "👍"
DEFAULT_COOK_EMOJI = "🍳"
# The longest emoji value accepted: a family emoji with skin tones is about a dozen code points.
_MAX_EMOJI_LENGTH = 16
# Skin-tone modifiers and emoji/text variation selectors: 👍🏽 and 👍️ count as 👍.
_EMOJI_MODIFIERS = dict.fromkeys([*range(0x1F3FB, 0x1F400), 0xFE0E, 0xFE0F])


def plain_emoji(emoji: str) -> str:
    """``emoji`` without skin tone and variation selector, for comparing reactions."""
    return emoji.translate(_EMOJI_MODIFIERS)


def parse_emoji(value: object, where: str) -> str:
    """A reaction emoji from the config or a chat override, surrounding whitespace stripped.

    Signal reactions are single emojis, so a value with whitespace, without any non-ASCII
    character (``+1``, ``ok``) or longer than `_MAX_EMOJI_LENGTH` could never match one.
    """
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: must be a non-empty string, got {value!r}")
    emoji = value.strip()
    if any(c.isspace() for c in emoji) or emoji.isascii() or len(emoji) > _MAX_EMOJI_LENGTH:
        raise ConfigError(f"{where}: must be a single emoji, got {value!r}")
    return emoji


def check_emojis(emoji: str, cook_emoji: str) -> None:
    """Both reaction emojis must differ, or a reaction could not tell coming from cooking."""
    if plain_emoji(emoji) == plain_emoji(cook_emoji):
        raise ConfigError(f"cook_emoji: must differ from emoji, both are {emoji!r}")


UNTIL_DINNER = "until_dinner"


@dataclass(frozen=True)
class Config:
    """Behaviour from the TOML config file."""

    timezone: ZoneInfo
    emoji: str  # confirms; on the dinner announcement: "I'm coming"
    cook_emoji: str  # on the dinner announcement: "I'm coming and I'll help cook"
    # How late a missed action may still be performed. None: until dinner starts.
    catch_up_grace: dt.timedelta | None
    schedule: Schedule
    templates: Templates
    profile: Profile
    commands: Commands
    decision: Decision

    def when(self, point: WeeklyTime, week: dt.date) -> dt.datetime:
        """When `point` happens in the dinner week whose dinner falls on `week`.

        Computed in wall-clock time, so a point keeps its local time across a DST change.
        """
        if week.weekday() != self.schedule.dinner.weekday:
            raise ValueError(f"{week} is not a dinner day ({self.schedule.dinner})")
        dinner = dt.datetime.combine(week, self.schedule.dinner.time)
        local = dinner - dt.timedelta(minutes=point.minutes_before(self.schedule.dinner))
        return local.replace(tzinfo=self.timezone)

    def placeholder_values(self) -> dict[str, str]:
        """Values for COMMON_PLACEHOLDERS; message-specific ones (e.g. count) are added later."""
        s = self.schedule
        return {
            "emoji": self.emoji,
            "cook_emoji": self.cook_emoji,
            "flat_ask_day_de": WEEKDAYS_DE[s.flat_ask.weekday],
            "flat_ask_day_en": WEEKDAYS_EN[s.flat_ask.weekday],
            "deadline": f"{s.flat_deadline.time:%H:%M}",
            "deadline_day_de": WEEKDAYS_DE[s.flat_deadline.weekday],
            "deadline_day_en": WEEKDAYS_EN[s.flat_deadline.weekday],
            "rsvp_by": f"{s.rsvp_by.time:%H:%M}",
            "rsvp_by_day_de": WEEKDAYS_DE[s.rsvp_by.weekday],
            "rsvp_by_day_en": WEEKDAYS_EN[s.rsvp_by.weekday],
            "cook_time": f"{s.cook.time:%H:%M}",
            "cook_day_de": WEEKDAYS_DE[s.cook.weekday],
            "cook_day_en": WEEKDAYS_EN[s.cook.weekday],
            "dinner_time": f"{s.dinner.time:%H:%M}",
            "dinner_day_de": WEEKDAYS_DE[s.dinner.weekday],
            "dinner_day_en": WEEKDAYS_EN[s.dinner.weekday],
        }


def parse_config(data: Mapping[str, Any], base_dir: Path | None = None) -> Config:
    """Validate a parsed config file. Relative paths in it resolve against ``base_dir``
    (the config file's directory; default: the working directory)."""
    _reject_unknown(
        data,
        {
            "timezone",
            "emoji",
            "cook_emoji",
            "catch_up_grace",
            "schedule",
            "decision",
            "templates",
            "profile",
            "commands",
        },
        "config",
    )

    tz_name = data.get("timezone", DEFAULT_TIMEZONE)
    try:
        if not isinstance(tz_name, str):
            raise ValueError
        timezone = ZoneInfo(tz_name)
    except ValueError, ZoneInfoNotFoundError:
        raise ConfigError(f"timezone: unknown timezone {tz_name!r}") from None

    emoji = parse_emoji(data.get("emoji", DEFAULT_EMOJI), "emoji")
    cook_emoji = parse_emoji(data.get("cook_emoji", DEFAULT_COOK_EMOJI), "cook_emoji")
    check_emojis(emoji, cook_emoji)

    grace = data.get("catch_up_grace", UNTIL_DINNER)
    catch_up_grace: dt.timedelta | None
    if grace == UNTIL_DINNER:
        catch_up_grace = None
    elif isinstance(grace, int) and not isinstance(grace, bool) and grace > 0:
        catch_up_grace = dt.timedelta(minutes=grace)
    else:
        raise ConfigError(
            f"catch_up_grace: must be {UNTIL_DINNER!r} or a positive number of minutes, "
            f"got {grace!r}"
        )

    return Config(
        timezone=timezone,
        emoji=emoji,
        cook_emoji=cook_emoji,
        catch_up_grace=catch_up_grace,
        schedule=_parse_schedule(data.get("schedule")),
        templates=_parse_templates(data.get("templates")),
        profile=_parse_profile(data.get("profile"), base_dir or Path()),
        commands=_parse_commands(data.get("commands")),
        decision=_parse_decision(data.get("decision")),
    )


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read config file {path}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML in {path}: {e}") from None
    return parse_config(data, base_dir=path.parent)


# --- Settings -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    env: Env
    config: Config


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Load env vars (default: the process environment) and the config file they point to."""
    env = load_env(os.environ if environ is None else environ)
    return Settings(env=env, config=load_config(env.config_path))


# --- Helpers ------------------------------------------------------------------------------------


def _table(raw: object, where: str) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{where}: must be a table, got {raw!r}")
    return raw


def _reject_unknown(table: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}"
        )
