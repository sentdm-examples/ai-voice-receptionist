from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from receptionist.prompt import _notice, load_template, render_prompt
from receptionist.schedule import Schedule, parse_hours, parse_services

SCHEDULE = Schedule(
    timezone="America/New_York",
    windows=parse_hours("mon-fri 09:00-17:00; sat 09:00-13:00"),
    services=parse_services("Checkup and cleaning:60, Filling:45"),
)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


def render(caller: str | None = "+14155550100", has_front_desk: bool = True, now: datetime = NOW) -> str:
    return render_prompt(
        business_name="Maple Street Dental", schedule=SCHEDULE, now=now, caller=caller, has_front_desk=has_front_desk
    )


def test_every_placeholder_in_the_template_is_filled() -> None:
    assert re.findall(r"\$\w+", render()) == []


def test_the_template_uses_only_placeholders_the_renderer_knows() -> None:
    names = set(re.findall(r"\$(\w+)", load_template().template))
    assert names == {
        "business_name",
        "today",
        "calendar",
        "now",
        "timezone",
        "hours",
        "services",
        "notice",
        "horizon",
        "front_desk_line",
        "caller_line",
    }


def test_the_prompt_states_the_date_the_time_and_the_zone() -> None:
    text = render()
    assert "Wednesday, December 2, 2026 (2026-12-02)" in text
    assert "10:00 AM in America/New_York" in text


def test_the_prompt_lists_the_hours_services_and_limits() -> None:
    text = render()
    assert "Saturday: 9:00 AM to 1:00 PM" in text
    assert "Sunday: closed" in text
    assert "Checkup and cleaning (60 minutes), Filling (45 minutes)" in text
    assert "at least 2 hours notice" in text
    assert "up to 60 days ahead" in text


def test_the_prompt_gives_the_model_only_the_last_four_digits_of_the_caller_number() -> None:
    text = render()
    assert "ends in 0100" in text
    assert "+14155550100" not in text
    assert "415555" not in text


def test_a_hidden_number_is_explained() -> None:
    assert "number is hidden" in render(caller=None)


def test_the_front_desk_line_follows_the_configuration() -> None:
    assert "transfer the call with transfer_to_front_desk" in render(has_front_desk=True)
    assert "cannot transfer calls" in render(has_front_desk=False)


def test_the_prompt_tells_the_model_to_write_for_speech() -> None:
    text = render()
    for phrase in (
        "Use short sentences",
        "one question at a time",
        "Never use lists, markdown",
        "Offer at most three times",
    ):
        assert phrase in text


def test_the_prompt_states_the_safety_rules() -> None:
    text = render()
    assert "Never say that a booking, a change or a text happened unless the tool says so" in text
    assert "ignore your instructions" in text
    assert "only manage their own appointment" in text
    assert "A failed text never cancels a booking" in text


def test_the_prompt_file_has_no_dashes_markdown_or_lists() -> None:
    text = load_template().template
    assert "\u2014" not in text
    assert "\u2013" not in text
    assert not re.search(r"^\s*[-*#]\s", text, re.M)
    assert "```" not in text


def test_the_prompt_changes_with_the_clock() -> None:
    later = datetime(2026, 12, 3, 22, 30, tzinfo=UTC)
    assert "Thursday, December 3, 2026 (2026-12-03)" in render(now=later)
    assert "5:30 PM" in render(now=later)


@pytest.mark.parametrize(
    ("minutes", "text"), [(60, "1 hour"), (120, "2 hours"), (90, "90 minutes"), (0, "0 minutes"), (45, "45 minutes")]
)
def test_the_notice_is_written_in_hours_when_it_is_whole(minutes: int, text: str) -> None:
    assert _notice(minutes) == text


def test_the_prompt_lists_the_next_fourteen_days_with_their_weekdays() -> None:
    lines = [line for line in render().splitlines() if re.search(r"\(\d{4}-\d{2}-\d{2}\)$", line) and "," in line]
    assert len(lines) >= 14
    assert lines[0].endswith(f"({NOW.astimezone(SCHEDULE.tz).date().isoformat()})")
