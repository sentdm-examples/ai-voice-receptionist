from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UNIT_MINUTES = 5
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
SERVICE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 '&/\-]{1,39}$")

Windows = dict[int, tuple[tuple[int, int], ...]]


class RuleViolation(Exception):
    """A booking rule refused a request. The message is plain text that is safe to read to a caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Service:
    name: str
    minutes: int


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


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


def parse_services(text: str) -> tuple[Service, ...]:
    """Parses `Checkup and cleaning:60, Filling:45` into services with a length in minutes."""
    services: list[Service] = []
    for entry in (part.strip() for part in text.split(",")):
        if not entry:
            continue
        name, _, minutes_text = entry.rpartition(":")
        name = name.strip()
        if not name or not minutes_text.strip().isdigit():
            raise ValueError(f"'{entry}' is not a service. Write it as Name:minutes, for example Filling:45.")
        if not SERVICE_NAME.match(name):
            raise ValueError(f"The service name '{name}' must be 2 to 40 characters and start with a letter.")
        minutes = int(minutes_text)
        if minutes < UNIT_MINUTES or minutes > 480 or minutes % UNIT_MINUTES:
            raise ValueError(f"The length of '{name}' must be a multiple of {UNIT_MINUTES} between 5 and 480 minutes.")
        if any(existing.name.lower() == name.lower() for existing in services):
            raise ValueError(f"The service '{name}' is listed twice.")
        services.append(Service(name, minutes))
    if not services:
        raise ValueError("No services are set. Write them as Checkup and cleaning:60, Filling:45.")
    return tuple(services)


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


class Schedule:
    """Opening hours, services and booking limits. Pure functions of the inputs, so every rule is testable."""

    def __init__(
        self,
        *,
        timezone: str,
        windows: Windows,
        services: tuple[Service, ...],
        closed_dates: frozenset[date] = frozenset(),
        slot_minutes: int = 30,
        min_notice_minutes: int = 120,
        max_booking_days: int = 60,
    ) -> None:
        try:
            self.tz = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"'{timezone}' is not a time zone name. Use a name such as America/New_York.") from None
        self.windows = windows
        self.services = services
        self.closed_dates = closed_dates
        self.slot_minutes = slot_minutes
        self.min_notice = timedelta(minutes=min_notice_minutes)
        self.max_booking_days = max_booking_days

    def local(self, moment: datetime) -> datetime:
        return moment.astimezone(self.tz)

    def today(self, now: datetime) -> date:
        return self.local(now).date()

    def last_day(self, now: datetime) -> date:
        return self.today(now) + timedelta(days=self.max_booking_days)

    def find_service(self, text: str) -> Service:
        wanted = " ".join(text.lower().split())
        if not wanted:
            raise RuleViolation("unknown_service", f"Say which service the caller wants. {self.service_list()}")
        for service in self.services:
            if service.name.lower() == wanted:
                return service
        tokens = [token for token in re.split(r"[^a-z0-9]+", wanted) if token]
        matches = [
            service
            for service in self.services
            if tokens
            and all(
                any(word.startswith(token) for word in re.split(r"[^a-z0-9]+", service.name.lower()))
                for token in tokens
            )
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = ", ".join(service.name for service in matches)
            raise RuleViolation("unknown_service", f"'{text}' fits more than one service: {names}. Ask which one.")
        raise RuleViolation("unknown_service", f"There is no service called '{text}'. {self.service_list()}")

    def service_list(self) -> str:
        return "The services are " + ", ".join(f"{s.name} ({s.minutes} minutes)" for s in self.services) + "."

    def _at(self, day: date, minute: int, *, strict: bool) -> datetime | None:
        naive = datetime.combine(day, time()) + timedelta(minutes=minute)
        moment = naive.replace(tzinfo=self.tz).astimezone(UTC)
        if strict and moment.astimezone(self.tz).replace(tzinfo=None) != naive:
            return None
        return moment

    def closed_reason(self, day: date) -> str | None:
        if day in self.closed_dates:
            return f"We are closed on {format_date_spoken(day)}."
        if not self.windows.get(day.weekday()):
            return f"We are closed on {DAY_NAMES[day.weekday()]}s."
        return None

    def window_text(self, day: date) -> str:
        windows = self.windows.get(day.weekday(), ())
        if not windows:
            return "closed"
        return " and ".join(f"{format_clock(a)} to {format_clock(b)}" for a, b in windows)

    def hours_summary(self) -> str:
        lines = []
        for index, name in enumerate(DAY_NAMES):
            windows = self.windows.get(index, ())
            text = " and ".join(f"{format_clock(a)} to {format_clock(b)}" for a, b in windows) if windows else "closed"
            lines.append(f"{name}: {text}")
        return "; ".join(lines)

    def day_slots(self, day: date, service: Service) -> list[Slot]:
        """Every start time on `day` that fits the hours, the slot grid and the daylight saving rules."""
        if self.closed_reason(day):
            return []
        slots: list[Slot] = []
        for opens, closes in self.windows[day.weekday()]:
            close = self._at(day, closes, strict=False)
            assert close is not None
            minute = opens
            while minute < closes:
                start = self._at(day, minute, strict=True)
                if start is not None:
                    end = start + timedelta(minutes=service.minutes)
                    if end <= close:
                        slots.append(Slot(start, end))
                minute += self.slot_minutes
        return slots

    def check_bookable(self, start: datetime, service: Service, now: datetime) -> None:
        local = self.local(start)
        day = local.date()
        reason = self.closed_reason(day)
        if reason:
            raise RuleViolation("closed", reason)
        if start not in {slot.start for slot in self.day_slots(day, service)}:
            minute = local.hour * 60 + local.minute
            inside = any(a <= minute and minute + service.minutes <= b for a, b in self.windows[day.weekday()])
            if inside and not (local.second or local.microsecond):
                raise RuleViolation(
                    "off_grid",
                    f"Appointments start every {self.slot_minutes} minutes from opening time. "
                    "Offer one of the times from find_slots.",
                )
            raise RuleViolation(
                "outside_hours",
                f"{DAY_NAMES[day.weekday()]} hours are {self.window_text(day)}, and {service.name} takes "
                f"{service.minutes} minutes, so it has to start and finish inside those hours.",
            )
        if start < now + self.min_notice:
            hours, rest = divmod(int(self.min_notice.total_seconds() // 60), 60)
            notice = f"{hours} hours" if hours and not rest else f"{int(self.min_notice.total_seconds() // 60)} minutes"
            raise RuleViolation("too_soon", f"That time is too soon. Appointments need at least {notice} notice.")
        if day > self.last_day(now):
            raise RuleViolation(
                "too_far",
                f"We only book {self.max_booking_days} days ahead, up to {format_date_spoken(self.last_day(now))}.",
            )
