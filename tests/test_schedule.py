from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from receptionist import schedule as schedule_module
from receptionist.schedule import (
    Schedule,
    format_clock,
    format_date_short,
    format_date_spoken,
    format_time,
    parse_dates,
    parse_hours,
)

NY = "America/New_York"


def make(hours: str = "mon-fri 09:00-17:00; sat 09:00-13:00", **overrides: object) -> Schedule:
    values: dict[str, object] = {"timezone": NY, "windows": parse_hours(hours), **overrides}
    return Schedule(**values)  # type: ignore[arg-type]


def utc(day: str, hour: int, minute: int = 0) -> datetime:
    parsed = date.fromisoformat(day)
    return datetime(parsed.year, parsed.month, parsed.day, hour, minute, tzinfo=UTC)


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


def test_parse_dates_reads_iso_dates() -> None:
    assert parse_dates("2026-12-25, 2027-01-01") == {date(2026, 12, 25), date(2027, 1, 1)}
    assert parse_dates("") == frozenset()


def test_parse_dates_rejects_other_formats() -> None:
    with pytest.raises(ValueError, match="2026-12-25"):
        parse_dates("12/25/2026")


def test_an_unknown_time_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        make(timezone="Mars/Olympus")


def test_a_closed_date_has_a_reason() -> None:
    schedule = make(closed_dates=parse_dates("2026-12-25"))
    assert schedule.closed_reason(date(2026, 12, 25)) == "We are closed on Friday, December 25."


def test_a_day_without_hours_is_closed_with_a_reason() -> None:
    assert make().closed_reason(date(2026, 12, 6)) == "We are closed on Sundays."
    assert make().closed_reason(date(2026, 12, 3)) is None


def test_the_office_is_open_inside_a_window_and_closed_outside_it() -> None:
    schedule = make()
    assert schedule.is_open(utc("2026-12-02", 15))
    assert not schedule.is_open(utc("2026-12-02", 23))
    assert not schedule.is_open(utc("2026-12-02", 13))
    assert not schedule.is_open(utc("2026-12-06", 17))


def test_the_window_opens_on_the_minute_and_closes_on_the_minute() -> None:
    schedule = make()
    assert schedule.is_open(utc("2026-12-02", 14))
    assert not schedule.is_open(utc("2026-12-02", 13, 59))
    assert schedule.is_open(utc("2026-12-02", 21, 59))
    assert not schedule.is_open(utc("2026-12-02", 22))


def test_a_lunch_break_is_closed() -> None:
    schedule = make("mon-fri 09:00-12:00; mon-fri 13:00-17:00")
    assert schedule.is_open(utc("2026-12-02", 16, 59))
    assert not schedule.is_open(utc("2026-12-02", 17))
    assert not schedule.is_open(utc("2026-12-02", 17, 30))
    assert schedule.is_open(utc("2026-12-02", 18))


def test_a_closed_date_is_closed_all_day() -> None:
    schedule = make(closed_dates=parse_dates("2026-12-02"))
    assert not schedule.is_open(utc("2026-12-02", 15))


def test_the_business_day_follows_the_business_time_zone_not_utc() -> None:
    assert make().today(utc("2026-12-03", 3, 30)) == date(2026, 12, 2)


def test_other_time_zones_shift_the_local_hours() -> None:
    schedule = make(timezone="America/Los_Angeles")
    assert not schedule.is_open(utc("2026-12-03", 16, 59))
    assert schedule.is_open(utc("2026-12-03", 17))


def test_the_hours_follow_daylight_saving_time() -> None:
    schedule = make()
    assert schedule.is_open(utc("2026-07-01", 13))
    assert not schedule.is_open(utc("2026-07-01", 12, 59))
    assert schedule.local(utc("2026-07-01", 13)).hour == 9


@pytest.mark.parametrize(
    ("minutes", "text"), [(0, "12:00 AM"), (545, "9:05 AM"), (720, "12:00 PM"), (1015, "4:55 PM"), (1439, "11:59 PM")]
)
def test_format_clock_uses_a_twelve_hour_clock(minutes: int, text: str) -> None:
    assert format_clock(minutes) == text


def test_format_time_reads_the_clock_of_a_moment() -> None:
    assert format_time(datetime(2026, 12, 2, 17, 30)) == "5:30 PM"


def test_dates_are_formatted_the_way_the_sent_templates_expect() -> None:
    assert format_date_short(date(2026, 11, 28)) == "Nov 28, 2026"
    assert format_date_spoken(date(2026, 12, 8)) == "Tuesday, December 8"


def test_hours_summary_lists_every_day() -> None:
    summary = make().hours_summary()
    assert summary.startswith("Monday: 9:00 AM to 5:00 PM")
    assert "Saturday: 9:00 AM to 1:00 PM" in summary
    assert "Sunday: closed" in summary


def test_hours_summary_joins_the_windows_of_a_day() -> None:
    summary = make("mon 08:00-12:00; mon 13:00-17:00").hours_summary()
    assert summary.startswith("Monday: 8:00 AM to 12:00 PM and 1:00 PM to 5:00 PM")


def test_parse_on_call_schedule_reads_weekday_ranges_lists_and_case() -> None:
    parser = getattr(schedule_module, "parse_on_call_schedule", None)
    assert parser is not None
    found = parser("Mon-Thu:+12125550100; Fri-Sun:+12125550101")
    assert found == {
        0: "+12125550100",
        1: "+12125550100",
        2: "+12125550100",
        3: "+12125550100",
        4: "+12125550101",
        5: "+12125550101",
        6: "+12125550101",
    }
    assert parser("  ") == {}
    assert parser("Monday,Wed:+12125550100") == {0: "+12125550100", 2: "+12125550100"}


@pytest.mark.parametrize(
    "text",
    ["Funday:+12125550100", "Fri-Mon:+12125550100", "Mon:", "Mon+12125550100"],
)
def test_parse_on_call_schedule_rejects_malformed_entries_and_names_the_entry(text: str) -> None:
    parser = getattr(schedule_module, "parse_on_call_schedule", None)
    assert parser is not None
    with pytest.raises(ValueError, match="on-call entry") as error:
        parser(text)
    assert text in str(error.value)


def test_parse_on_call_schedule_rejects_duplicate_weekdays() -> None:
    parser = getattr(schedule_module, "parse_on_call_schedule", None)
    assert parser is not None
    with pytest.raises(ValueError, match="Monday") as error:
        parser("Mon:+12125550100; mon:+12125550101")
    assert "mon:+12125550101" in str(error.value)


def test_on_call_schedule_resolves_in_business_time_and_falls_back() -> None:
    assert hasattr(Schedule, "on_call_number")
    schedule = make(on_call={0: "+12125550100", 4: "+12125550101"})
    assert schedule.on_call_number(utc("2026-12-04", 15)) == "+12125550101"
    assert schedule.on_call_number(utc("2026-12-07", 15)) == "+12125550100"
    assert schedule.on_call_number(utc("2026-12-02", 15), "+14155550188") == "+14155550188"


def test_after_midnight_calls_count_for_the_previous_weekdays_shift() -> None:
    assert hasattr(Schedule, "on_call_number")
    schedule = make(
        on_call={
            0: "+12125550100",
            1: "+12125550100",
            2: "+12125550100",
            3: "+12125550100",
            4: "+12125550101",
            5: "+12125550101",
            6: "+12125550101",
        }
    )
    assert schedule.on_call_number(utc("2026-12-07", 7)) == "+12125550101"
    assert schedule.on_call_number(utc("2026-12-07", 10, 59)) == "+12125550101"
    assert schedule.on_call_number(utc("2026-12-07", 11)) == "+12125550100"
    assert schedule.on_call_number(utc("2026-12-07", 4, 30)) == "+12125550101"
