from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from receptionist.schedule import (
    RuleViolation,
    Schedule,
    Service,
    Slot,
    format_clock,
    format_date_short,
    format_date_spoken,
    parse_dates,
    parse_hours,
    parse_services,
)

NY = ZoneInfo("America/New_York")
SERVICES = parse_services("Checkup and cleaning:60, Filling:45, Whitening:60, Emergency visit:30")
CHECKUP = SERVICES[0]
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


def make(hours: str = "mon-fri 09:00-17:00; sat 09:00-13:00", **overrides: object) -> Schedule:
    values: dict[str, object] = {
        "timezone": "America/New_York",
        "windows": parse_hours(hours),
        "services": SERVICES,
        "slot_minutes": 30,
        "min_notice_minutes": 120,
        "max_booking_days": 60,
        **overrides,
    }
    return Schedule(**values)  # type: ignore[arg-type]


def at(day: str, hour: int, minute: int = 0) -> datetime:
    parsed = date.fromisoformat(day)
    return datetime(parsed.year, parsed.month, parsed.day, hour, minute, tzinfo=NY).astimezone(UTC)


def starts(slots: Sequence[Slot]) -> list[str]:
    return [f"{s.start.astimezone(NY):%H:%M}" for s in slots]


def test_parse_hours_reads_ranges_and_lists() -> None:
    windows = parse_hours("mon-fri 09:00-17:00; sat 09:00-13:00")
    assert windows[0] == ((540, 1020),)
    assert windows[4] == ((540, 1020),)
    assert windows[5] == ((540, 780),)
    assert 6 not in windows


def test_parse_hours_supports_a_lunch_break_and_day_lists() -> None:
    windows = parse_hours("mon,wed 08:00-12:00; mon,wed 13:00-17:00")
    assert windows[0] == ((480, 720), (780, 1020))
    assert 1 not in windows


def test_parse_hours_accepts_full_day_names_and_midnight_close() -> None:
    assert parse_hours("sunday 10:00-24:00")[6] == ((600, 1440),)


@pytest.mark.parametrize(
    "text",
    ["", "mon-fri", "mon-fri 9-17", "funday 09:00-17:00", "fri-mon 09:00-17:00", "mon 17:00-09:00", "mon 09:00-25:00"],
)
def test_parse_hours_rejects_malformed_entries(text: str) -> None:
    with pytest.raises(ValueError, match=r"\S"):
        parse_hours(text)


def test_parse_hours_rejects_overlapping_windows() -> None:
    with pytest.raises(ValueError, match="overlap"):
        parse_hours("mon 09:00-12:00; mon 11:00-15:00")


def test_parse_services_reads_names_and_minutes() -> None:
    assert SERVICES[1].name == "Filling"
    assert SERVICES[1].minutes == 45


@pytest.mark.parametrize(
    "text",
    ["", "Filling", "Filling:abc", "Filling:7", "Filling:600", "1Filling:30", "Filling:30, filling:45"],
)
def test_parse_services_rejects_bad_entries(text: str) -> None:
    with pytest.raises(ValueError, match=r"\S"):
        parse_services(text)


def test_parse_dates_reads_iso_dates() -> None:
    assert parse_dates("2026-12-25, 2027-01-01") == {date(2026, 12, 25), date(2027, 1, 1)}
    assert parse_dates("") == frozenset()


def test_parse_dates_rejects_other_formats() -> None:
    with pytest.raises(ValueError, match="2026-12-25"):
        parse_dates("12/25/2026")


def test_an_unknown_time_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        make(timezone="Mars/Olympus")


def test_slots_fill_the_day_on_the_grid() -> None:
    slots = make().day_slots(date(2026, 12, 3), CHECKUP)
    assert starts(slots)[0] == "09:00"
    assert starts(slots)[-1] == "16:00"
    assert len(slots) == 15


def test_a_longer_service_stops_earlier_so_it_ends_by_closing_time() -> None:
    assert starts(make().day_slots(date(2026, 12, 3), Service("Long", 90)))[-1] == "15:30"


def test_saturday_uses_its_own_hours() -> None:
    slots = make().day_slots(date(2026, 12, 5), CHECKUP)
    assert starts(slots) == ["09:00", "09:30", "10:00", "10:30", "11:00", "11:30", "12:00"]


def test_sunday_has_no_slots() -> None:
    assert make().day_slots(date(2026, 12, 6), CHECKUP) == []


def test_a_closed_date_has_no_slots_and_a_reason() -> None:
    schedule = make(closed_dates=parse_dates("2026-12-25"))
    assert schedule.day_slots(date(2026, 12, 25), CHECKUP) == []
    assert schedule.closed_reason(date(2026, 12, 25)) == "We are closed on Friday, December 25."


def test_a_lunch_break_removes_the_slots_inside_it() -> None:
    schedule = make("mon-fri 09:00-12:00; mon-fri 13:00-17:00")
    assert "12:00" not in starts(schedule.day_slots(date(2026, 12, 3), Service("Quick", 30)))
    assert "11:30" in starts(schedule.day_slots(date(2026, 12, 3), Service("Quick", 30)))
    assert "13:00" in starts(schedule.day_slots(date(2026, 12, 3), Service("Quick", 30)))


def test_a_slot_that_would_cross_the_lunch_break_is_not_offered() -> None:
    schedule = make("mon-fri 09:00-12:00; mon-fri 13:00-17:00")
    assert "11:30" not in starts(schedule.day_slots(date(2026, 12, 3), CHECKUP))


def test_the_spring_forward_day_skips_the_hour_that_does_not_exist() -> None:
    schedule = make("sun 00:00-06:00")
    slots = starts(schedule.day_slots(date(2026, 3, 8), Service("Quick", 30)))
    assert "02:00" not in slots
    assert "02:30" not in slots
    assert slots[:4] == ["00:00", "00:30", "01:00", "01:30"]
    assert slots[4] == "03:00"


def test_the_fall_back_day_lists_each_local_time_once() -> None:
    schedule = make("sun 00:00-06:00")
    slots = schedule.day_slots(date(2026, 11, 1), Service("Quick", 30))
    local = starts(slots)
    assert len(local) == len(set(local)) == 12
    assert len({slot.start for slot in slots}) == 12


def test_a_service_that_crosses_the_fall_back_hour_uses_real_elapsed_time() -> None:
    schedule = make("sun 00:00-04:00")
    slots = schedule.day_slots(date(2026, 11, 1), Service("Long", 180))
    assert starts(slots)[:3] == ["00:00", "00:30", "01:00"]
    assert slots[0].end - slots[0].start == timedelta(hours=3)
    assert slots[0].end.astimezone(NY).hour == 2


def test_a_service_ending_exactly_at_close_after_spring_forward_is_still_offered() -> None:
    schedule = make("sun 00:00-04:00")
    slots = schedule.day_slots(date(2026, 3, 8), Service("Quick", 60))
    assert slots[-1].end == at("2026-03-08", 4)


def test_find_service_matches_exact_and_partial_names() -> None:
    schedule = make()
    assert schedule.find_service("filling") == SERVICES[1]
    assert schedule.find_service("Checkup and cleaning") == CHECKUP
    assert schedule.find_service("cleaning") == CHECKUP
    assert schedule.find_service("emergency") == SERVICES[3]


def test_find_service_refuses_unknown_and_ambiguous_names() -> None:
    schedule = make()
    with pytest.raises(RuleViolation) as unknown:
        schedule.find_service("root canal")
    assert unknown.value.code == "unknown_service"
    assert "Filling" in unknown.value.message
    with pytest.raises(RuleViolation) as ambiguous:
        make(services=parse_services("Teeth whitening:60, Teeth cleaning:45")).find_service("teeth")
    assert "more than one" in ambiguous.value.message
    with pytest.raises(RuleViolation):
        schedule.find_service("   ")


def test_check_bookable_accepts_a_good_slot() -> None:
    make().check_bookable(at("2026-12-03", 10), CHECKUP, NOW)


@pytest.mark.parametrize(
    ("moment", "code"),
    [
        (at("2026-12-06", 10), "closed"),
        (at("2026-12-03", 8), "outside_hours"),
        (at("2026-12-03", 16, 30), "outside_hours"),
        (at("2026-12-03", 10, 15), "off_grid"),
        (at("2026-12-02", 11), "too_soon"),
        (at("2026-12-01", 10), "too_soon"),
        (at("2027-03-01", 10), "too_far"),
    ],
)
def test_check_bookable_refuses_each_rule_with_its_own_code(moment: datetime, code: str) -> None:
    with pytest.raises(RuleViolation) as error:
        make().check_bookable(moment, CHECKUP, NOW)
    assert error.value.code == code


def test_the_notice_rule_is_inclusive_at_exactly_two_hours() -> None:
    make().check_bookable(at("2026-12-02", 12), CHECKUP, NOW)


def test_the_booking_horizon_ends_on_the_last_day() -> None:
    schedule = make(max_booking_days=10)
    last = schedule.last_day(NOW)
    assert last == date(2026, 12, 12)
    schedule.check_bookable(at("2026-12-11", 10), CHECKUP, NOW)
    with pytest.raises(RuleViolation) as error:
        schedule.check_bookable(at("2026-12-14", 10), CHECKUP, NOW)
    assert error.value.code == "too_far"


def test_the_business_day_follows_the_business_time_zone_not_utc() -> None:
    late = datetime(2026, 12, 3, 3, 30, tzinfo=UTC)
    assert make().today(late) == date(2026, 12, 2)


def test_other_time_zones_shift_the_local_hours() -> None:
    schedule = make(timezone="America/Los_Angeles")
    slots = schedule.day_slots(date(2026, 12, 3), CHECKUP)
    assert slots[0].start == datetime(2026, 12, 3, 17, 0, tzinfo=UTC)


def test_the_message_names_the_hours_of_that_day() -> None:
    with pytest.raises(RuleViolation) as error:
        make().check_bookable(at("2026-12-05", 14), CHECKUP, NOW)
    assert "9:00 AM to 1:00 PM" in error.value.message


@pytest.mark.parametrize(
    ("minutes", "text"), [(0, "12:00 AM"), (545, "9:05 AM"), (720, "12:00 PM"), (1015, "4:55 PM"), (1439, "11:59 PM")]
)
def test_format_clock_uses_a_twelve_hour_clock(minutes: int, text: str) -> None:
    assert format_clock(minutes) == text


def test_dates_are_formatted_the_way_the_sent_templates_expect() -> None:
    assert format_date_short(date(2026, 11, 28)) == "Nov 28, 2026"
    assert format_date_spoken(date(2026, 12, 8)) == "Tuesday, December 8"


def test_hours_summary_lists_every_day() -> None:
    summary = make().hours_summary()
    assert summary.startswith("Monday: 9:00 AM to 5:00 PM")
    assert "Sunday: closed" in summary
