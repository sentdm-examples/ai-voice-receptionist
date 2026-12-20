from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
DAY_KEYS = {name[:3].lower(): index for index, name in enumerate(DAY_NAMES)}
TIME_PART = re.compile(r"^(\d{1,2}):(\d{2})$")
CATEGORY_LABEL = re.compile(r"^[A-Za-z][A-Za-z0-9 ,'&/\-]{1,59}$")
URGENCIES = ("emergency", "urgent", "routine")
ACTIONS = ("transfer", "alert", "next_day")
MAX_TRIAGE_RULES = 40
ON_CALL_ROLLOVER_HOUR = 6

Windows = dict[int, tuple[tuple[int, int], ...]]


class RuleViolation(Exception):
    """A rule refused a request. The message is plain text that is safe to read to a caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def format_clock(minutes: int) -> str:
    hour, minute = divmod(minutes % 1440, 60)
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12}:{minute:02d} {suffix}"


def format_time(moment: datetime) -> str:
    return format_clock(moment.hour * 60 + moment.minute)


def format_date_short(day: date) -> str:
    return f"{MONTH_NAMES[day.month - 1][:3]} {day.day}, {day.year}"


def format_date_spoken(day: date) -> str:
    return f"{DAY_NAMES[day.weekday()]}, {MONTH_NAMES[day.month - 1]} {day.day}"


def _parse_clock(text: str, *, allow_midnight_end: bool = False) -> int:
    match = TIME_PART.match(text.strip())
    if not match:
        raise ValueError(f"'{text.strip()}' is not a time. Write times as 09:00 or 17:30.")
    hour, minute = int(match.group(1)), int(match.group(2))
    if allow_midnight_end and (hour, minute) == (24, 0):
        return 1440
    if hour > 23 or minute > 59:
        raise ValueError(f"'{text.strip()}' is not a time of day. Use 00:00 to 23:59.")
    return hour * 60 + minute


def _day_index(token: str) -> int | None:
    token = token.strip().lower()
    if token in DAY_KEYS:
        return DAY_KEYS[token]
    full = [name.lower() for name in DAY_NAMES]
    return full.index(token) if token in full else None


def _parse_days(text: str) -> list[int]:
    days: list[int] = []
    for part in text.split(","):
        part = part.strip().lower()
        if not part:
            continue
        first, _, last = part.partition("-")
        start = _day_index(first)
        end = _day_index(last) if last else start
        if start is None or end is None:
            raise ValueError(f"'{part}' is not a day. Use mon, tue, wed, thu, fri, sat or sun.")
        if end < start:
            raise ValueError(f"The range '{part}' runs backwards. Write it in week order, such as mon-fri.")
        days.extend(range(start, end + 1))
    if not days:
        raise ValueError("An hours entry needs at least one day.")
    return days


def parse_hours(text: str) -> Windows:
    """Parses entries such as `mon-fri 09:00-17:00; sat 09:00-13:00`. A day without an entry is closed."""
    found: dict[int, list[tuple[int, int]]] = {}
    entries = [entry.strip() for entry in text.split(";") if entry.strip()]
    if not entries:
        raise ValueError("Opening hours are empty. Write them as mon-fri 09:00-17:00; sat 09:00-13:00.")
    for entry in entries:
        days_part, _, range_part = entry.rpartition(" ")
        opens, _, closes = range_part.partition("-")
        if not days_part or not closes:
            raise ValueError(f"'{entry}' is not an hours entry. Write it as mon-fri 09:00-17:00.")
        start = _parse_clock(opens)
        end = _parse_clock(closes, allow_midnight_end=True)
        if end <= start:
            raise ValueError(f"'{entry}' closes before it opens.")
        for day in _parse_days(days_part):
            found.setdefault(day, []).append((start, end))
    windows: Windows = {}
    for day, entries_for_day in found.items():
        ordered = sorted(entries_for_day)
        for earlier, later in itertools.pairwise(ordered):
            if later[0] < earlier[1]:
                raise ValueError(f"The hours for {DAY_NAMES[day]} overlap.")
        windows[day] = tuple(ordered)
    return windows


@dataclass(frozen=True)
class TriageRule:
    """One category of maintenance problem, how urgent it is and what happens when a caller reports it."""

    category: str
    urgency: str
    action: str


def normalize_label(text: str) -> str:
    return " ".join(text.lower().split())


def parse_triage_rules(text: str) -> tuple[TriageRule, ...]:
    """Parses `Active flooding:emergency:transfer; Pests:routine:next_day` into triage rules.

    Each entry is a category label, an urgency (emergency, urgent or routine) and an action (transfer, alert or
    next_day). An emergency always transfers, because a safety answer of yes forces an emergency that transfers.
    """
    rules: list[TriageRule] = []
    for entry in (part.strip() for part in text.split(";")):
        if not entry:
            continue
        parts = [piece.strip() for piece in entry.rsplit(":", 2)]
        if len(parts) != 3 or not all(parts):
            raise ValueError(
                f"'{entry}' is not a triage rule. Write it as Category label:urgency:action, "
                "for example Pests:routine:next_day."
            )
        label, urgency, action = parts[0], parts[1].lower(), parts[2].lower()
        if not CATEGORY_LABEL.match(label):
            raise ValueError(
                f"The category label '{label}' in '{entry}' must be 2 to 60 characters and start with a letter."
            )
        if urgency not in URGENCIES:
            raise ValueError(f"'{parts[1]}' in '{entry}' is not an urgency. Use {', '.join(URGENCIES)}.")
        if action not in ACTIONS:
            raise ValueError(f"'{parts[2]}' in '{entry}' is not an action. Use {', '.join(ACTIONS)}.")
        if urgency == "emergency" and action != "transfer":
            raise ValueError(f"'{entry}' is an emergency, and an emergency has to use the action transfer.")
        if any(normalize_label(existing.category) == normalize_label(label) for existing in rules):
            raise ValueError(f"The category '{label}' is listed twice.")
        rules.append(TriageRule(" ".join(label.split()), urgency, action))
    if not rules:
        raise ValueError(
            "No triage rules are set. Write them as Active flooding:emergency:transfer; Pests:routine:next_day."
        )
    if len(rules) > MAX_TRIAGE_RULES:
        raise ValueError(f"There are {len(rules)} triage rules, and the most allowed is {MAX_TRIAGE_RULES}.")
    return tuple(rules)


def category_list(rules: tuple[TriageRule, ...]) -> str:
    return "The categories are " + "; ".join(rule.category for rule in rules) + "."


def find_rule(rules: tuple[TriageRule, ...], text: str) -> TriageRule:
    """The rule whose category label the model gave. The match ignores case and extra spaces and nothing else."""
    wanted = normalize_label(text)
    for rule in rules:
        if normalize_label(rule.category) == wanted:
            return rule
    raise RuleViolation(
        "unknown_category",
        f"'{text}' is not one of the categories. {category_list(rules)} Pick the closest one, exactly as written.",
    )


def parse_dates(text: str) -> frozenset[date]:
    days: set[date] = set()
    for part in (item.strip() for item in text.split(",")):
        if not part:
            continue
        try:
            days.add(date.fromisoformat(part))
        except ValueError:
            raise ValueError(f"'{part}' is not a date. Write closed dates as 2026-12-25.") from None
    return frozenset(days)


def parse_on_call_schedule(text: str, validate_number: Callable[[str, str], str] | None = None) -> dict[int, str]:
    """Parses entries such as `Mon-Thu:+12125550100; Fri-Sun:+12125550101` into weekday numbers."""
    found: dict[int, str] = {}
    entries = [entry.strip() for entry in text.split(";") if entry.strip()]
    for entry in entries:
        days_part, separator, number = entry.partition(":")
        days_part = days_part.strip()
        number = number.strip()
        if not separator or not days_part or not number:
            raise ValueError(
                f"'{entry}' is not an on-call entry. Write it as Mon-Thu:+12125550100; Fri-Sun:+12125550101."
            )
        try:
            days = _parse_days(days_part)
            if validate_number is not None:
                number = validate_number(number, entry)
        except ValueError as error:
            raise ValueError(f"'{entry}' is not a valid on-call entry: {error}") from None
        for day in days:
            if day in found:
                raise ValueError(f"'{entry}' assigns {DAY_NAMES[day]} again. Each weekday may have only one number.")
            found[day] = number
    return found


class Schedule:
    """The opening hours of the office. Pure functions of the inputs, so every rule is testable."""

    def __init__(
        self,
        *,
        timezone: str,
        windows: Windows,
        closed_dates: frozenset[date] = frozenset(),
        on_call: Mapping[int, str] | None = None,
    ) -> None:
        try:
            self.tz = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"'{timezone}' is not a time zone name. Use a name such as America/New_York.") from None
        self.windows = windows
        self.closed_dates = closed_dates
        self.on_call = dict(on_call or {})

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(self.tz)

    def today(self, now: datetime) -> date:
        return self.local(now).date()

    def closed_reason(self, day: date) -> str | None:
        if day in self.closed_dates:
            return f"We are closed on {format_date_spoken(day)}."
        if not self.windows.get(day.weekday()):
            return f"We are closed on {DAY_NAMES[day.weekday()]}s."
        return None

    def on_call_day(self, now: datetime) -> int:
        """The weekday an on-call shift belongs to. Before 06:00 local it is the previous day's shift."""
        local = self.local(now)
        day = local.date()
        if local.hour < ON_CALL_ROLLOVER_HOUR:
            day -= timedelta(days=1)
        return day.weekday()

    def on_call_number(self, now: datetime, fallback: str = "") -> str:
        return self.on_call.get(self.on_call_day(now), fallback)

    def is_open(self, now: datetime) -> bool:
        """Whether the office is open at `now`: not a closed date, and inside a window of that weekday."""
        local = self.local(now)
        if self.closed_reason(local.date()):
            return False
        minute = local.hour * 60 + local.minute
        return any(opens <= minute < closes for opens, closes in self.windows.get(local.weekday(), ()))

    def hours_summary(self) -> str:
        lines = []
        for index, name in enumerate(DAY_NAMES):
            windows = self.windows.get(index, ())
            text = " and ".join(f"{format_clock(a)} to {format_clock(b)}" for a, b in windows) if windows else "closed"
            lines.append(f"{name}: {text}")
        return "; ".join(lines)
