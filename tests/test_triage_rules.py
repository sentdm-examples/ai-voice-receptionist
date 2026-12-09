"""The triage rules parser, the category lookup and the office hours check that sit in schedule.py."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from receptionist.config import DEFAULT_MAINTENANCE_RULES
from receptionist.schedule import (
    MAX_TRIAGE_RULES,
    RuleViolation,
    Schedule,
    TriageRule,
    category_list,
    find_rule,
    normalize_label,
    parse_hours,
    parse_triage_rules,
)


def test_the_sample_rules_are_the_table_of_the_plan() -> None:
    assert parse_triage_rules(DEFAULT_MAINTENANCE_RULES) == (
        TriageRule("Gas smell or carbon monoxide alarm", "emergency", "transfer"),
        TriageRule("Fire, smoke or sparking", "emergency", "transfer"),
        TriageRule("Active flooding", "emergency", "transfer"),
        TriageRule("No heat", "urgent", "alert"),
        TriageRule("Lockout", "urgent", "alert"),
        TriageRule("Appliance or fixture", "routine", "next_day"),
        TriageRule("Clogged sink or toilet", "routine", "next_day"),
        TriageRule("Pests", "routine", "next_day"),
    )


def test_a_rule_is_a_label_an_urgency_and_an_action() -> None:
    assert parse_triage_rules("Roof leak:emergency:transfer") == (TriageRule("Roof leak", "emergency", "transfer"),)


def test_entries_are_split_on_semicolons_and_extra_spaces_are_ignored() -> None:
    rules = parse_triage_rules("  Roof leak : emergency : transfer ;;  Pests:routine:next_day ; ")
    assert [rule.category for rule in rules] == ["Roof leak", "Pests"]


def test_urgency_and_action_may_be_written_in_capitals() -> None:
    assert parse_triage_rules("Pests:ROUTINE:Next_Day") == (TriageRule("Pests", "routine", "next_day"),)


def test_inner_spaces_of_a_label_are_collapsed() -> None:
    assert parse_triage_rules("Clogged   sink:routine:next_day")[0].category == "Clogged sink"


def test_a_label_may_hold_commas_and_slashes() -> None:
    rules = parse_triage_rules("Fire, smoke or sparking:emergency:transfer; Heat/AC out:urgent:alert")
    assert [rule.category for rule in rules] == ["Fire, smoke or sparking", "Heat/AC out"]


@pytest.mark.parametrize(
    ("urgency", "action"), [(u, a) for u in ("urgent", "routine") for a in ("transfer", "alert", "next_day")]
)
def test_every_combination_except_an_emergency_that_does_not_transfer_is_allowed(urgency: str, action: str) -> None:
    assert parse_triage_rules(f"Thing:{urgency}:{action}")[0] == TriageRule("Thing", urgency, action)


@pytest.mark.parametrize("action", ["alert", "next_day"])
def test_an_emergency_has_to_transfer(action: str) -> None:
    with pytest.raises(ValueError, match="is an emergency, and an emergency has to use the action transfer") as caught:
        parse_triage_rules(f"Gas smell:emergency:{action}")
    assert f"'Gas smell:emergency:{action}'" in str(caught.value)


@pytest.mark.parametrize("text", ["", "   ", ";", " ; ; "])
def test_no_rules_at_all_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="No triage rules are set"):
        parse_triage_rules(text)


def parse_error(text: str) -> str:
    with pytest.raises(ValueError, match=r".") as caught:
        parse_triage_rules(text)
    return str(caught.value)


@pytest.mark.parametrize(
    "entry",
    [
        "Pests",
        "Pests:routine",
        "Pests:routine:",
        ":routine:next_day",
        "Pests::next_day",
        "Pests:routine:next_day:extra",
    ],
)
def test_an_entry_with_a_missing_or_extra_part_is_named_in_the_message(entry: str) -> None:
    assert f"'{entry}'" in parse_error(f"Active flooding:emergency:transfer; {entry}")


def test_the_message_for_a_malformed_entry_shows_an_example() -> None:
    assert parse_error("Pests:routine") == (
        "'Pests:routine' is not a triage rule. Write it as Category label:urgency:action, "
        "for example Pests:routine:next_day."
    )


@pytest.mark.parametrize("urgency", ["critical", "high", "low", "now", "emergancy"])
def test_an_unknown_urgency_is_named_with_the_choices(urgency: str) -> None:
    message = parse_error(f"Pests:{urgency}:next_day")
    assert f"'{urgency}'" in message
    assert f"'Pests:{urgency}:next_day'" in message
    assert "emergency, urgent, routine" in message


@pytest.mark.parametrize("action", ["page", "call", "nextday", "wake", "ignore"])
def test_an_unknown_action_is_named_with_the_choices(action: str) -> None:
    message = parse_error(f"Pests:routine:{action}")
    assert f"'{action}'" in message
    assert "transfer, alert, next_day" in message


@pytest.mark.parametrize("label", ["1 Pests", "P", "-Pests", "Pests!", "Pests <b>", "x" * 61, "Pests\u2014bugs"])
def test_a_label_that_cannot_be_spoken_or_shown_is_refused(label: str) -> None:
    assert "must be 2 to 60 characters and start with a letter" in parse_error(f"{label}:routine:next_day")


def test_a_category_listed_twice_is_refused_whatever_its_case() -> None:
    with pytest.raises(ValueError, match="The category 'PESTS' is listed twice"):
        parse_triage_rules("Pests:routine:next_day; PESTS:urgent:alert")


def test_a_category_listed_twice_with_different_spacing_is_refused() -> None:
    with pytest.raises(ValueError, match="listed twice"):
        parse_triage_rules("Clogged sink:routine:next_day; clogged   SINK:routine:next_day")


def test_the_number_of_rules_is_capped() -> None:
    many = "; ".join(
        f"Category {chr(65 + index // 26)}{chr(65 + index % 26)}:routine:next_day"
        for index in range(MAX_TRIAGE_RULES + 1)
    )
    with pytest.raises(ValueError, match=f"most allowed is {MAX_TRIAGE_RULES}"):
        parse_triage_rules(many)
    assert len(parse_triage_rules(many.rsplit("; ", 1)[0])) == MAX_TRIAGE_RULES


def test_the_first_bad_entry_is_the_one_reported() -> None:
    message = parse_error("Pests:routine:next_day; Bad:urgency:alert; Worse:whatever:page")
    assert "'urgency'" in message
    assert "Worse" not in message


RULES = parse_triage_rules(DEFAULT_MAINTENANCE_RULES)


@pytest.mark.parametrize("text", ["Pests", "pests", "  PESTS ", "pEsTs"])
def test_a_category_is_found_whatever_its_case_and_spacing(text: str) -> None:
    assert find_rule(RULES, text).category == "Pests"


def test_a_label_with_a_comma_is_found() -> None:
    assert find_rule(RULES, "fire, smoke or sparking").urgency == "emergency"


@pytest.mark.parametrize("text", ["", "   ", "Pest", "Clogged", "Noisy neighbor", "Pests and mice", "Heat"])
def test_a_category_that_is_not_listed_is_refused_with_the_list(text: str) -> None:
    with pytest.raises(RuleViolation) as caught:
        find_rule(RULES, text)
    assert caught.value.code == "unknown_category"
    assert category_list(RULES) in caught.value.message
    assert "Pick the closest one, exactly as written." in caught.value.message


def test_the_category_list_names_every_label() -> None:
    assert category_list(RULES).startswith(
        "The categories are Gas smell or carbon monoxide alarm; Fire, smoke or sparking;"
    )
    assert category_list(RULES).endswith("Pests.")


def test_labels_are_compared_without_case_or_extra_spaces() -> None:
    assert normalize_label("  Clogged   SINK ") == "clogged sink"


SCHEDULE = Schedule(
    timezone="America/New_York",
    windows=parse_hours("mon-fri 09:00-17:00; sat 09:00-13:00"),
    closed_dates=frozenset({datetime(2026, 12, 25).date()}),
)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (datetime(2026, 12, 2, 14, 0, tzinfo=UTC), True),  # Wednesday 9:00, the minute the office opens
        (datetime(2026, 12, 2, 13, 59, tzinfo=UTC), False),  # one minute before
        (datetime(2026, 12, 2, 21, 59, tzinfo=UTC), True),  # 4:59 PM
        (datetime(2026, 12, 2, 22, 0, tzinfo=UTC), False),  # 5:00 PM, closed
        (datetime(2026, 12, 2, 3, 0, tzinfo=UTC), False),  # Tuesday night
        (datetime(2026, 12, 5, 16, 0, tzinfo=UTC), True),  # Saturday 11:00
        (datetime(2026, 12, 5, 18, 0, tzinfo=UTC), False),  # Saturday 1:00 PM
        (datetime(2026, 12, 6, 17, 0, tzinfo=UTC), False),  # Sunday noon
        (datetime(2026, 12, 25, 17, 0, tzinfo=UTC), False),  # a closed date on a Friday
    ],
)
def test_the_office_is_open_inside_its_hours_only(moment: datetime, expected: bool) -> None:
    assert SCHEDULE.is_open(moment) is expected


def test_the_office_hours_follow_the_time_zone_of_the_business() -> None:
    moment = datetime(2026, 7, 1, 13, 30, tzinfo=UTC)  # 9:30 AM in New York during daylight saving time
    assert SCHEDULE.is_open(moment) is True
    assert SCHEDULE.is_open(datetime(2026, 7, 1, 12, 30, tzinfo=UTC)) is False


def test_a_split_day_is_closed_at_lunch() -> None:
    split = Schedule(
        timezone="America/New_York",
        windows=parse_hours("mon-fri 09:00-12:00; mon-fri 13:00-17:00"),
    )
    assert split.is_open(datetime(2026, 12, 2, 16, 59, tzinfo=UTC)) is True  # 11:59
    assert split.is_open(datetime(2026, 12, 2, 17, 30, tzinfo=UTC)) is False  # 12:30
    assert split.is_open(datetime(2026, 12, 2, 18, 30, tzinfo=UTC)) is True  # 13:30
