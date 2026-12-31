"""The work order module: ticket numbers, the duplicate window, own-number access and status changes."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

from receptionist.db import Database
from receptionist.models import Base, WorkOrder
from receptionist.schedule import RuleViolation, parse_triage_rules
from receptionist.workorders import (
    MAX_STORED_DESCRIPTION,
    SafetyAnswers,
    clean_description,
    clean_name,
    clean_unit,
    decide_triage,
    parse_ticket,
    spoken_ticket,
    unit_key,
)

from .conftest import CALLER, OTHER, World
from .maintenance import GAS, NO, report, stored


def test_the_first_tickets_count_up_from_a_base(world: World) -> None:
    first = report(world, unit="1A")
    second = report(world, unit="1B")
    assert first.work_order.ticket == "WO-1001"
    assert second.work_order.ticket == "WO-1002"


def test_a_ticket_is_looked_up_by_its_number(world: World) -> None:
    created = report(world).work_order
    assert stored(world, created.ticket).id == created.id
    assert world.state.work_orders.get("WO-9999") is None


@pytest.mark.parametrize("text", ["WO-1042", "wo-1042", "WO 1042", "WO1042", "1042", " WO-1042 "])
def test_ticket_numbers_are_read_in_the_ways_people_write_them(text: str) -> None:
    assert parse_ticket(text) == 42


@pytest.mark.parametrize("text", ["", "WO-", "WO-12", "abc", "WO-1000", "WO-0999", "WO-1042x", "XX-1042", "WO--1042"])
def test_text_that_is_not_a_ticket_number_is_refused(text: str) -> None:
    assert parse_ticket(text) is None


def test_a_ticket_is_spoken_one_digit_at_a_time(world: World) -> None:
    order = report(world).work_order
    assert spoken_ticket(order) == "W O 1 0 0 1"


@pytest.mark.parametrize("unit", ["4B", "4b", "Apt 4B", "#4B", "unit 4 B", "Apartment 4-B"])
def test_the_same_unit_written_differently_is_one_unit(unit: str) -> None:
    assert unit_key(unit) in {"4b"}


def test_different_units_stay_different() -> None:
    assert unit_key("4B") != unit_key("4C")
    assert unit_key("12") != unit_key("1")


def test_a_unit_that_is_only_a_filler_word_keeps_its_letters() -> None:
    assert unit_key("Unit") == "unit"


@pytest.mark.parametrize(("raw", "clean"), [("  4B  ", "4B"), ("Apt   12", "Apt 12"), ("B-204", "B-204")])
def test_good_units_are_cleaned(raw: str, clean: str) -> None:
    assert clean_unit(raw) == clean


@pytest.mark.parametrize("raw", ["", "   ", "<script>", "4B; DROP TABLE", "x" * 31, "4B\u2014", "-4"])
def test_bad_units_are_refused(raw: str) -> None:
    with pytest.raises(RuleViolation) as caught:
        clean_unit(raw)
    assert caught.value.code == "invalid_unit"


def test_descriptions_have_a_least_and_a_most() -> None:
    assert clean_description("  Leak   under the sink ") == "Leak under the sink"
    with pytest.raises(RuleViolation):
        clean_description("ab")
    with pytest.raises(RuleViolation):
        clean_description("x" * 501)


def test_description_filters_controls_after_splitting_whitespace() -> None:
    assert clean_description("Sink\x00 leaks\x07 badly") == "Sink leaks badly"
    assert clean_description("Café!\n\u202e\u200b\tLea\u202cks") == "Café! Leaks"
    with pytest.raises(RuleViolation):
        clean_description("\u200b" * 3)


def test_a_report_stores_every_field(world: World) -> None:
    created = report(world, safety=GAS, category="Pests").work_order
    row = stored(world, created.ticket)
    assert (row.phone, row.callback_phone, row.sms_phone) == (CALLER, CALLER, "")
    assert (row.tenant_name, row.unit, row.category) == ("Maria Lopez", "4B", "Pests")
    assert (row.urgency, row.action, row.status) == ("emergency", "transfer", "open")
    assert row.description == "Ants in the kitchen"
    assert row.call_id == "call_1"
    assert (row.revision, row.sms_status, row.sms_attempts, row.needs_office) == (1, "pending", 0, False)
    assert row.safety_answers == (
        '{"gas_smell": true, "carbon_monoxide_alarm": false, "water_near_outlets": false, "fire_or_smoke": false}'
    )


def test_created_and_updated_times_come_from_the_clock(world: World) -> None:
    row = report(world).work_order
    assert row.created_at == world.clock.now()
    assert row.updated_at == world.clock.now()


def test_tickets_made_at_the_same_moment_never_share_a_number(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=100)

    def make(index: int) -> str:
        return report(world, unit=f"{index}A").work_order.ticket

    with ThreadPoolExecutor(max_workers=12) as pool:
        tickets = list(pool.map(make, range(1, 41)))
    assert len(set(tickets)) == 40
    assert sorted(tickets) == [f"WO-{1000 + number}" for number in range(1, 41)]


def test_two_calls_at_once_about_the_same_problem_make_one_ticket(world: World) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: report(world), range(8)))
    assert sum(1 for result in results if result.created) == 1
    assert len({result.work_order.ticket for result in results}) == 1
    assert len(world.state.work_orders.find_open(CALLER)) == 1


def test_a_second_report_inside_the_window_joins_the_open_ticket(world: World) -> None:
    first = report(world, description="Ants in the kitchen").work_order
    world.clock.advance(minutes=30)
    second = report(world, description="They are in the bathroom too")
    assert second.created is False
    assert second.work_order.ticket == first.ticket
    row = stored(world, first.ticket)
    assert row.description.startswith("Ants in the kitchen\nUpdate Dec 2, 2026, 10:30 AM: They are in the bathroom too")
    assert row.created_at == first.created_at
    assert row.updated_at == world.clock.now()
    assert len(world.state.work_orders.find_open(CALLER)) == 1


def test_a_second_report_after_the_window_makes_a_new_ticket(world: World) -> None:
    first = report(world).work_order
    world.clock.advance(minutes=121)
    second = report(world)
    assert second.created is True
    assert second.work_order.ticket != first.ticket


def test_the_window_edge_still_counts_as_a_duplicate(world: World) -> None:
    first = report(world).work_order
    world.clock.advance(minutes=120)
    assert report(world).work_order.ticket == first.ticket
    world.clock.advance(minutes=1)
    assert report(world).created is True


def test_the_window_is_a_setting(make_world: Callable[..., World]) -> None:
    world = make_world(duplicate_window_minutes=10)
    first = report(world).work_order
    world.clock.advance(minutes=11)
    assert report(world).work_order.ticket != first.ticket


def test_the_same_unit_with_another_category_is_a_new_ticket(world: World) -> None:
    first = report(world, category="Pests").work_order
    second = report(world, category="Clogged sink or toilet")
    assert second.created is True
    assert second.work_order.ticket != first.ticket


def test_the_same_category_in_another_unit_is_a_new_ticket(world: World) -> None:
    first = report(world, unit="4B").work_order
    second = report(world, unit="5B")
    assert second.created is True
    assert second.work_order.ticket != first.ticket


def test_another_number_never_joins_a_ticket_it_did_not_raise(world: World) -> None:
    first = report(world, phone=CALLER).work_order
    other = report(world, phone=OTHER, callback=OTHER)
    assert other.created is True
    assert other.work_order.ticket != first.ticket
    assert stored(world, first.ticket).description == "Ants in the kitchen"


def test_a_unit_written_another_way_still_joins(world: World) -> None:
    first = report(world, unit="4B").work_order
    second = report(world, unit="apartment 4b", description="Still there, more of them")
    assert second.created is False
    assert second.work_order.ticket == first.ticket


@pytest.mark.parametrize("status", ["resolved", "cancelled"])
def test_a_closed_ticket_is_never_joined(world: World, status: str) -> None:
    first = report(world).work_order
    world.state.work_orders.update_status(first.ticket, status)
    second = report(world)
    assert second.created is True


@pytest.mark.parametrize("status", ["in_progress", "scheduled"])
def test_a_ticket_being_worked_on_is_still_joined(world: World, status: str) -> None:
    first = report(world).work_order
    world.state.work_orders.update_status(first.ticket, status)
    assert report(world).work_order.ticket == first.ticket


def test_a_hidden_number_never_joins_a_ticket(world: World) -> None:
    first = report(world, phone="", callback=OTHER)
    second = report(world, phone="", callback=OTHER)
    assert first.created
    assert second.created
    assert first.work_order.ticket != second.work_order.ticket


def test_the_same_words_are_not_added_twice(world: World) -> None:
    first = report(world, description="Ants in the kitchen").work_order
    world.clock.advance(minutes=5)
    report(world, description="ants in the KITCHEN")
    row = stored(world, first.ticket)
    assert row.description == "Ants in the kitchen"
    assert row.updated_at == world.clock.now()


def test_a_long_history_stops_growing(world: World) -> None:
    first = report(world, description="Ants in the kitchen").work_order
    for index in range(40):
        report(world, description=f"Update number {index} " + "word " * 80)
    assert len(stored(world, first.ticket).description) <= MAX_STORED_DESCRIPTION


def test_a_dangerous_second_report_raises_the_ticket(world: World) -> None:
    first = report(world, category="Pests").work_order
    again = report(world, category="Pests", safety=GAS, description="Now I smell gas too")
    assert again.created is False
    assert again.raised is True
    row = stored(world, first.ticket)
    assert (row.urgency, row.action) == ("emergency", "transfer")
    assert '"gas_smell": true' in row.safety_answers


def test_a_calmer_second_report_never_lowers_the_ticket(world: World) -> None:
    first = report(world, category="Pests", safety=GAS).work_order
    again = report(world, category="Pests", description="It is quiet now")
    assert again.raised is False
    row = stored(world, first.ticket)
    assert (row.urgency, row.action) == ("emergency", "transfer")
    assert '"gas_smell": true' in row.safety_answers


@pytest.mark.parametrize("number", ["12345", "+1415555", "not a number", "+1 (415) 555-0100", "4155550100"])
def test_a_phone_number_that_is_not_complete_is_refused(world: World, number: str) -> None:
    with pytest.raises(RuleViolation) as caught:
        report(world, callback=number)
    assert caught.value.code == "invalid_number"
    assert world.state.work_orders.find_open(CALLER) == []


def test_a_caller_number_that_is_not_complete_is_refused(world: World) -> None:
    with pytest.raises(RuleViolation):
        report(world, phone="415555")


def test_an_emergency_may_be_logged_with_no_number_at_all(world: World) -> None:
    created = report(world, phone="", callback="", safety=GAS).work_order
    assert (created.callback_phone, created.sms_phone) == ("", "")


def test_a_ticket_with_a_bad_unit_or_description_is_not_made(world: World) -> None:
    with pytest.raises(RuleViolation):
        report(world, unit="<b>")
    with pytest.raises(RuleViolation):
        report(world, description="x")
    assert world.state.work_orders.list_for_admin(10) == []


def test_find_open_returns_only_the_tickets_of_that_number(world: World) -> None:
    mine = report(world, phone=CALLER).work_order
    report(world, phone=OTHER, callback=OTHER, unit="9Z")
    found = world.state.work_orders.find_open(CALLER)
    assert [order.ticket for order in found] == [mine.ticket]
    assert world.state.work_orders.find_open(OTHER)[0].ticket != mine.ticket


def test_find_open_lists_newest_first_and_skips_closed_ones(world: World) -> None:
    old = report(world, unit="1A").work_order
    world.clock.advance(hours=3)
    done = report(world, unit="2A").work_order
    world.clock.advance(hours=3)
    new = report(world, unit="3A").work_order
    world.state.work_orders.update_status(done.ticket, "resolved")
    found = world.state.work_orders.find_open(CALLER)
    assert [order.ticket for order in found] == [new.ticket, old.ticket]


def test_find_open_for_a_hidden_number_finds_nothing(world: World) -> None:
    report(world, phone="", callback=OTHER)
    assert world.state.work_orders.find_open("") == []
    assert world.state.work_orders.find_recent("") == []


def test_find_recent_includes_closed_tickets(world: World) -> None:
    order = report(world).work_order
    world.state.work_orders.update_status(order.ticket, "resolved")
    assert [row.ticket for row in world.state.work_orders.find_recent(CALLER)] == [order.ticket]


def test_a_status_change_starts_a_new_revision_and_clears_the_text(world: World) -> None:
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    world.clock.advance(minutes=10)
    changed = world.state.work_orders.update_status(order.ticket, "in_progress")
    assert (changed.status, changed.revision) == ("in_progress", 2)
    assert (changed.sms_status, changed.sms_message_id, changed.sms_attempts) == ("pending", None, 0)
    assert changed.updated_at == world.clock.now()


def test_the_same_status_again_changes_nothing(world: World) -> None:
    order = report(world).work_order
    with pytest.raises(RuleViolation) as caught:
        world.state.work_orders.update_status(order.ticket, "open")
    assert caught.value.code == "same_status"
    assert stored(world, order.ticket).revision == 1


@pytest.mark.parametrize("status", ["done", "OPEN", "", "closed"])
def test_an_unknown_status_is_refused(world: World, status: str) -> None:
    order = report(world).work_order
    with pytest.raises(RuleViolation) as caught:
        world.state.work_orders.update_status(order.ticket, status)
    assert caught.value.code == "invalid_status"


def test_an_unknown_ticket_cannot_change(world: World) -> None:
    with pytest.raises(RuleViolation) as caught:
        world.state.work_orders.update_status("WO-9999", "resolved")
    assert caught.value.code == "no_ticket"


def test_a_reopened_ticket_gets_another_revision(world: World) -> None:
    order = report(world).work_order
    service = world.state.work_orders
    service.update_status(order.ticket, "resolved")
    reopened = service.update_status(order.ticket, "open")
    assert reopened.revision == 3


def test_needs_office_is_flagged_with_a_reason(world: World) -> None:
    order = report(world).work_order
    world.state.work_orders.mark_needs_office(order.ticket, "The transfer did not connect. " + "x" * 300)
    row = stored(world, order.ticket)
    assert row.needs_office is True
    assert row.needs_office_reason is not None
    assert len(row.needs_office_reason) == 200


def test_flagging_an_unknown_ticket_does_nothing(world: World) -> None:
    world.state.work_orders.mark_needs_office("nonsense", "x")
    world.state.work_orders.mark_needs_office("WO-9999", "x")
    assert world.state.work_orders.list_for_admin(10) == []


def test_the_admin_list_puts_emergencies_first_then_urgent_then_routine_and_the_newest_first(
    make_world: Callable[..., World],
) -> None:
    world = make_world(max_tickets_per_number_per_hour=100)
    made: dict[str, str] = {}
    for label, category, safety in [
        ("routine old", "Pests", NO),
        ("urgent old", "No heat", NO),
        ("emergency old", "Active flooding", NO),
        ("routine new", "Appliance or fixture", NO),
        ("emergency new", "Pests", GAS),
        ("urgent new", "Lockout", NO),
    ]:
        world.clock.advance(minutes=1)
        made[label] = report(world, unit=label.replace(" ", "-"), category=category, safety=safety).work_order.ticket
    listed = [order.ticket for order in world.state.work_orders.list_for_admin(50)]
    assert listed == [
        made["emergency new"],
        made["emergency old"],
        made["urgent new"],
        made["urgent old"],
        made["routine new"],
        made["routine old"],
    ]


def test_the_admin_list_honours_its_limit(world: World) -> None:
    for index in range(5):
        report(world, unit=f"{index}C")
    assert len(world.state.work_orders.list_for_admin(3)) == 3


def test_a_number_cannot_make_more_than_the_hourly_limit_of_new_tickets(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=2)
    report(world, unit="1A")
    report(world, unit="2A")
    with pytest.raises(RuleViolation) as caught:
        report(world, unit="3A")
    assert caught.value.code == "too_many_requests"
    assert len(world.state.work_orders.list_for_admin(10)) == 2
    assert report(world, unit="3A", phone=OTHER).created
    assert not report(world, unit="1A", description="Still there").created


def test_the_hourly_limit_frees_up_as_tickets_age(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=1)
    report(world, unit="1A")
    world.clock.advance(minutes=59)
    with pytest.raises(RuleViolation):
        report(world, unit="2A")
    world.clock.advance(minutes=2)
    assert report(world, unit="2A").created


def test_an_emergency_is_logged_over_the_hourly_limit_with_the_text_held_back(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=1)
    report(world, unit="1A")
    emergency = report(world, unit="2A", safety=GAS)
    assert (emergency.created, emergency.limited, emergency.work_order.urgency) == (True, True, "emergency")
    assert report(world, unit="3A", category="Gas smell or carbon monoxide alarm").limited
    with pytest.raises(RuleViolation):
        report(world, unit="4A")


def test_calls_with_a_hidden_number_share_one_hourly_count(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=2)
    report(world, phone="", callback="", unit="1A")
    report(world, phone="", callback="", unit="2A")
    with pytest.raises(RuleViolation) as caught:
        report(world, phone="", callback="", unit="3A")
    assert caught.value.code == "too_many_requests"


def test_the_summary_counts(world: World) -> None:
    service = world.state.work_orders
    report(world, unit="1A")
    flood = report(world, unit="2A", category="Active flooding").work_order
    done = report(world, unit="3A").work_order
    service.update_status(done.ticket, "resolved")
    service.mark_needs_office(flood.ticket, "Nobody answered")
    assert service.counts() == {"open": 2, "emergencies": 1, "needs_office": 1, "texts_failed": 0}


def test_the_decision_forces_an_emergency_for_each_safety_answer() -> None:
    rule = parse_triage_rules("Pests:routine:next_day")[0]
    for index in range(4):
        answers = [False] * 4
        answers[index] = True
        decided = decide_triage(rule, SafetyAnswers(*answers))
        assert (decided.urgency, decided.action, decided.by_safety) == ("emergency", "transfer", True)
    calm = decide_triage(rule, NO)
    assert (calm.urgency, calm.action, calm.by_safety) == ("routine", "next_day", False)


def test_an_emergency_category_is_not_marked_as_decided_by_safety() -> None:
    rule = parse_triage_rules("Active flooding:emergency:transfer")[0]
    decided = decide_triage(rule, NO)
    assert (decided.urgency, decided.by_safety) == ("emergency", False)


def test_the_yes_answers_are_named_for_the_model() -> None:
    assert SafetyAnswers(True, False, True, False).yes_words() == "a gas smell, water near outlets"
    assert SafetyAnswers(False, False, False, False).yes_words() == ""


def test_old_answers_that_cannot_be_read_do_not_break_a_merge() -> None:
    assert SafetyAnswers(False, True, False, False).merged("not json") == SafetyAnswers(False, True, False, False)


def test_an_existing_database_gets_the_work_order_table_and_keeps_its_data(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_tables = [table for name, table in Base.metadata.tables.items() if name != "work_orders"]
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=old_tables)
    engine.dispose()
    with sqlite3.connect(path) as db:
        db.execute(
            "insert into calls (id, from_number, status, turns, started_at, updated_at) values "
            "('call_old', '+14155550100', 'completed', 3, '2026-12-01 12:00:00', '2026-12-01 12:00:00')"
        )
    with sqlite3.connect(path) as db:
        before = {row[0] for row in db.execute("select name from sqlite_master where type = 'table'")}
    assert "work_orders" not in before
    database = Database(f"sqlite:///{path}")
    try:
        assert "work_orders" in inspect(database.engine).get_table_names()
        with database.session() as session:
            assert session.execute(WorkOrder.__table__.select()).fetchall() == []
    finally:
        database.dispose()
    with sqlite3.connect(path) as db:
        assert db.execute("select id, turns from calls").fetchall() == [("call_old", 3)]


def test_the_database_hands_out_numbers_that_are_never_reused(world: World) -> None:
    first = report(world, unit="1A").work_order
    with world.state.db.session() as session:
        row = session.get(WorkOrder, first.id)
        assert row is not None
        session.delete(row)
        session.commit()
    second = report(world, unit="1B").work_order
    assert second.ticket == "WO-1002"


def test_a_report_made_a_day_later_is_a_new_ticket_even_with_the_same_words(world: World) -> None:
    first = report(world).work_order
    world.clock.advance(days=1)
    again = report(world)
    assert again.created is True
    assert again.work_order.ticket != first.ticket
    assert timedelta(days=1) <= again.work_order.created_at - first.created_at


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("Maria Lopez", "Maria Lopez"),
        ("  maria   lopez ", "maria lopez"),
        ("Jos\u00e9 Garc\u00eda", "Jos\u00e9 Garc\u00eda"),
        ("Jose\u0301", "Jos\u00e9"),
        ("O\u2019Brien", "O'Brien"),
        ("Anne-Marie", "Anne-Marie"),
        ("Dr. Moore", "Dr. Moore"),
    ],
)
def test_clean_name_accepts_ordinary_names(raw: str, clean: str) -> None:
    assert clean_name(raw) == clean


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "E",
        "Maria 42",
        "Maria <b>",
        "x" * 31,
        "123",
        "Maria\nLopez; DROP",
        "\U0001f600 Maria",
        "--",
        "Maria ... ... Lopez",
    ],
)
def test_clean_name_refuses_text_that_does_not_belong_in_a_text_message(raw: str) -> None:
    with pytest.raises(RuleViolation) as error:
        clean_name(raw)
    assert error.value.code == "invalid_name"
