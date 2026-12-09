"""Office messages: the model, the service, the hourly limit and the upgrade of an existing database."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import func, inspect, select

from receptionist.config import DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR, Settings
from receptionist.db import Database
from receptionist.models import MESSAGE_OFFSET, Base, OfficeMessage, WorkOrder
from receptionist.office_messages import (
    MAX_BODY,
    STATUSES,
    TOPICS,
    OfficeMessageService,
    clean_body,
    clean_topic,
    parse_reference,
    spoken_reference,
)
from receptionist.schedule import RuleViolation

from .conftest import CALLER, OTHER, FakeClock, World, make_settings


def leave(world: World, **overrides: Any) -> OfficeMessage:
    values: dict[str, Any] = {
        "phone": CALLER,
        "name": "Maria Lopez",
        "topic": "rent",
        "body": "I have a question about my rent.",
        "callback_phone": "",
        "call_id": "call_1",
    }
    values.update(overrides)
    return world.state.office_messages.create(**values)


def rows(world: World) -> list[OfficeMessage]:
    with world.state.db.session() as session:
        return list(session.scalars(select(OfficeMessage).order_by(OfficeMessage.id)))


def refused(world: World, **overrides: Any) -> RuleViolation:
    with pytest.raises(RuleViolation) as caught:
        leave(world, **overrides)
    return caught.value


def test_the_table_has_the_name_and_the_columns_of_a_message() -> None:
    table = Base.metadata.tables["office_messages"]
    assert set(table.columns.keys()) == {
        "id",
        "phone",
        "caller_name",
        "callback_phone",
        "topic",
        "body",
        "status",
        "call_id",
        "created_at",
        "updated_at",
    }
    assert table.c.id.primary_key
    assert MESSAGE_OFFSET == 2000


def test_the_first_reference_is_msg_2001_and_each_one_counts_up(world: World) -> None:
    first = leave(world)
    second = leave(world, body="Another question")
    assert (first.id, first.reference) == (1, "MSG-2001")
    assert (second.id, second.reference) == (2, "MSG-2002")


def test_a_message_keeps_every_field_and_starts_open(world: World) -> None:
    made = leave(world, callback_phone=OTHER, topic="complaint", body="Noise from the unit above.")
    found = rows(world)[0]
    assert (found.phone, found.caller_name, found.callback_phone) == (CALLER, "Maria Lopez", OTHER)
    assert (found.topic, found.body, found.status, found.call_id) == (
        "complaint",
        "Noise from the unit above.",
        "open",
        "call_1",
    )
    assert found.created_at == found.updated_at == world.clock.now()
    assert made.reference == found.reference


def test_a_message_does_not_need_a_call(world: World) -> None:
    assert leave(world, call_id=None).call_id is None


def test_a_hidden_caller_id_is_stored_as_an_empty_number(world: World) -> None:
    made = leave(world, phone="")
    assert made.phone == ""


@pytest.mark.parametrize("topic", TOPICS)
def test_every_topic_of_the_list_is_accepted(world: World, topic: str) -> None:
    assert leave(world, topic=topic).topic == topic


@pytest.mark.parametrize("raw", ["Leasing", " RENT ", "Complaint"])
def test_a_topic_is_matched_without_regard_to_case_and_spaces(raw: str) -> None:
    assert clean_topic(raw) == raw.strip().lower()


@pytest.mark.parametrize("topic", ["", "repairs", "maintenance", "leasing; drop table", "lease", "complaints"])
def test_a_topic_outside_the_list_is_refused(world: World, topic: str) -> None:
    assert refused(world, topic=topic).code == "invalid_topic"
    assert rows(world) == []


def test_the_topic_list_and_the_status_list_are_the_ones_of_the_contract() -> None:
    assert TOPICS == ("leasing", "rent", "complaint", "other")
    assert STATUSES == ("open", "handled")


@pytest.mark.parametrize("name", ["", "M", "1234", "Maria <b>", "a" * 31, "Ma---ria", "R2D2", "Maria@Lopez"])
def test_a_name_that_clean_name_refuses_is_refused(world: World, name: str) -> None:
    assert refused(world, name=name).code == "invalid_name"
    assert rows(world) == []


def test_a_name_is_tidied_the_way_a_work_order_name_is(world: World) -> None:
    assert leave(world, name="  Maria    Lopez ").caller_name == "Maria Lopez"
    assert leave(world, name="D\u2019Angelo").caller_name == "D'Angelo"


def test_the_text_may_be_one_character_long(world: World) -> None:
    assert leave(world, body="x").body == "x"


def test_the_text_may_be_the_longest_allowed(world: World) -> None:
    assert len(leave(world, body="x" * MAX_BODY).body) == 600


@pytest.mark.parametrize("body", ["x" * 601, "word " * 200])
def test_a_text_over_the_limit_is_refused(world: World, body: str) -> None:
    violation = refused(world, body=body)
    assert violation.code == "invalid_message"
    assert "600" in violation.message


@pytest.mark.parametrize("body", ["", "   ", " \t\n "])
def test_an_empty_text_is_refused(world: World, body: str) -> None:
    assert refused(world, body=body).code == "invalid_message"


@pytest.mark.parametrize(
    "character",
    ["\n", "\r", "\t", "\x00", "\x07", "\x1b", "\x7f", "\x85", "\u202e", "\u200b", "\u2066"],
)
def test_a_control_or_format_character_in_the_text_is_refused(world: World, character: str) -> None:
    assert refused(world, body=f"Please call{character}me back").code == "invalid_message"
    assert rows(world) == []


def test_spaces_inside_the_text_are_collapsed_and_the_ends_trimmed() -> None:
    assert clean_body("  Please   call me   back.  ") == "Please call me back."


def test_the_text_is_kept_as_written_and_never_changed_into_markup() -> None:
    assert clean_body("<b>rent</b> & more") == "<b>rent</b> & more"


def test_letters_beyond_ascii_are_allowed_in_the_text() -> None:
    assert clean_body("Quiero hablar del alquiler, por favor. \u00bfPueden llamar?") != ""


@pytest.mark.parametrize("number", ["415", "+1415555", "4155550100", "+0123456789", "call me", "+14155550100x"])
def test_a_callback_number_that_is_not_complete_e164_is_refused(world: World, number: str) -> None:
    assert refused(world, callback_phone=number).code == "invalid_number"
    assert rows(world) == []


def test_a_callback_number_in_e164_is_kept_and_an_empty_one_is_allowed(world: World) -> None:
    assert leave(world, callback_phone=OTHER).callback_phone == OTHER
    assert leave(world, callback_phone="").callback_phone == ""


@pytest.mark.parametrize("phone", ["4155550100", "+1415", "unknown"])
def test_a_caller_id_that_is_not_e164_is_refused(world: World, phone: str) -> None:
    assert refused(world, phone=phone).code == "invalid_number"


def test_a_refused_message_leaves_no_row_and_does_not_count_against_the_limit(world: World) -> None:
    for _ in range(10):
        refused(world, body="")
    assert rows(world) == []
    assert leave(world).reference == "MSG-2001"


def test_the_sixth_message_in_an_hour_from_one_number_is_refused(world: World) -> None:
    for number in range(5):
        leave(world, body=f"Message {number}")
    violation = refused(world, body="One more")
    assert violation.code == "too_many_messages"
    assert "no new message was saved" in violation.message
    assert "Do not try again" in violation.message
    assert len(rows(world)) == 5


def test_the_default_limit_is_five_an_hour() -> None:
    assert DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR == 5
    assert make_settings("sqlite://").max_messages_per_number_per_hour == 5


def test_the_limit_of_one_number_does_not_stop_another_number(world: World) -> None:
    for number in range(5):
        leave(world, body=f"Message {number}")
    assert leave(world, phone=OTHER).phone == OTHER


def test_messages_from_a_hidden_caller_id_share_one_count(world: World) -> None:
    for number in range(5):
        leave(world, phone="", body=f"Hidden {number}")
    assert refused(world, phone="").code == "too_many_messages"
    assert leave(world, phone=CALLER).phone == CALLER


def test_a_hidden_caller_id_cannot_get_round_the_limit_with_other_names_or_topics(world: World) -> None:
    for name in ["Maria Lopez", "Dana Whitfield", "Owen Park", "Grace Nguyen", "Liam Walker"]:
        leave(world, phone="", name=name, topic="complaint")
    assert refused(world, phone="", name="Tom Becker", topic="rent").code == "too_many_messages"


def test_an_hour_later_the_same_number_may_leave_a_message_again(world: World) -> None:
    for number in range(5):
        leave(world, body=f"Message {number}")
    world.clock.advance(minutes=59)
    assert refused(world).code == "too_many_messages"
    world.clock.advance(minutes=2)
    assert leave(world).reference == "MSG-2006"


def test_the_limit_counts_handled_messages_too(world: World) -> None:
    for number in range(5):
        leave(world, body=f"Message {number}")
    world.state.office_messages.update_status("MSG-2001", "handled")
    assert refused(world).code == "too_many_messages"


def test_the_limit_comes_from_the_setting(make_world: Callable[..., World]) -> None:
    world = make_world(max_messages_per_number_per_hour=2)
    leave(world)
    leave(world)
    assert refused(world).code == "too_many_messages"


def test_the_limit_of_messages_is_separate_from_the_limit_of_tickets(make_world: Callable[..., World]) -> None:
    from .maintenance import report

    world = make_world(max_messages_per_number_per_hour=1, max_tickets_per_number_per_hour=1)
    leave(world)
    assert report(world).created
    assert refused(world).code == "too_many_messages"


@pytest.mark.parametrize("value", [0, 101, -1])
def test_the_limit_setting_must_be_between_one_and_one_hundred(value: int) -> None:
    with pytest.raises(ValidationError, match="message limit"):
        Settings(_env_file=None, max_messages_per_number_per_hour=value)


@pytest.mark.parametrize("value", [1, 5, 100])
def test_the_limit_setting_accepts_one_to_one_hundred(value: int) -> None:
    assert make_settings("sqlite://", max_messages_per_number_per_hour=value).max_messages_per_number_per_hour == value


def test_the_limit_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_MESSAGES_PER_NUMBER_PER_HOUR", "7")
    assert Settings(_env_file=None).max_messages_per_number_per_hour == 7


@pytest.mark.parametrize(
    "text",
    ["MSG-2001", "msg-2001", "MSG 2001", "Msg2001", "2001", "  MSG-2001  "],
)
def test_a_reference_is_read_in_the_usual_spellings(text: str) -> None:
    assert parse_reference(text) == 1


@pytest.mark.parametrize("text", ["", "MSG-", "MSG-2000", "MSG-1", "WO-1001", "MSG-2001x", "-2001", "MSG-20 01", "abc"])
def test_a_text_that_is_not_a_reference_gives_none(text: str) -> None:
    assert parse_reference(text) is None


def test_a_message_is_found_by_reference(world: World) -> None:
    made = leave(world)
    found = world.state.office_messages.get("MSG-2001")
    assert found is not None
    assert found.id == made.id
    assert found.body == made.body


def test_an_unknown_reference_finds_nothing(world: World) -> None:
    leave(world)
    assert world.state.office_messages.get("MSG-2002") is None
    assert world.state.office_messages.get("WO-1001") is None
    assert world.state.office_messages.get("nonsense") is None


def test_the_reference_can_be_said_digit_by_digit(world: World) -> None:
    assert spoken_reference(leave(world)) == "M S G 2 0 0 1"


def test_the_list_puts_open_messages_first_and_the_newest_first_in_each_group(world: World) -> None:
    for label in ("a", "b", "c", "d"):
        world.clock.advance(minutes=1)
        leave(world, body=f"Message {label}", phone="" if label == "a" else CALLER)
    world.state.office_messages.update_status("MSG-2003", "handled")
    listed = [(m.reference, m.status) for m in world.state.office_messages.list_for_admin(50)]
    assert listed == [
        ("MSG-2004", "open"),
        ("MSG-2002", "open"),
        ("MSG-2001", "open"),
        ("MSG-2003", "handled"),
    ]


def test_messages_made_in_the_same_second_list_the_higher_reference_first(world: World) -> None:
    leave(world, body="first")
    leave(world, body="second")
    assert [m.reference for m in world.state.office_messages.list_for_admin(50)] == ["MSG-2002", "MSG-2001"]


def test_the_list_obeys_its_limit(world: World) -> None:
    for number in range(4):
        world.clock.advance(minutes=1)
        leave(world, phone=f"+141555501{number:02d}")
    assert [m.reference for m in world.state.office_messages.list_for_admin(2)] == ["MSG-2004", "MSG-2003"]
    assert world.state.office_messages.list_for_admin(1)[0].reference == "MSG-2004"
    assert len(world.state.office_messages.list_for_admin(200)) == 4


def test_an_empty_list_is_empty(world: World) -> None:
    assert world.state.office_messages.list_for_admin(200) == []


def test_a_message_can_be_marked_handled_and_opened_again(world: World) -> None:
    leave(world)
    world.clock.advance(minutes=30)
    handled = world.state.office_messages.update_status("MSG-2001", "handled")
    assert handled.status == "handled"
    assert handled.updated_at == world.clock.now()
    assert handled.created_at < handled.updated_at
    world.clock.advance(minutes=5)
    reopened = world.state.office_messages.update_status("MSG-2001", "open")
    assert reopened.status == "open"
    assert rows(world)[0].status == "open"


def test_the_same_status_again_is_refused(world: World) -> None:
    leave(world)
    with pytest.raises(RuleViolation) as caught:
        world.state.office_messages.update_status("MSG-2001", "open")
    assert caught.value.code == "same_status"
    assert "already open" in caught.value.message


def test_a_status_outside_the_list_is_refused(world: World) -> None:
    leave(world)
    with pytest.raises(RuleViolation) as caught:
        world.state.office_messages.update_status("MSG-2001", "resolved")
    assert caught.value.code == "invalid_status"
    assert rows(world)[0].status == "open"


@pytest.mark.parametrize("reference", ["MSG-2009", "WO-1001", "nonsense", ""])
def test_a_status_change_of_an_unknown_message_is_refused(world: World, reference: str) -> None:
    with pytest.raises(RuleViolation) as caught:
        world.state.office_messages.update_status(reference, "handled")
    assert caught.value.code == "no_message"


def test_a_status_change_never_touches_the_text_or_the_number(world: World) -> None:
    before = leave(world, callback_phone=OTHER)
    after = world.state.office_messages.update_status("MSG-2001", "handled")
    assert (after.body, after.phone, after.callback_phone, after.caller_name) == (
        before.body,
        before.phone,
        before.callback_phone,
        before.caller_name,
    )


def test_the_count_of_open_messages_follows_the_status(world: World) -> None:
    assert world.state.office_messages.counts() == {"open": 0}
    leave(world)
    leave(world, phone=OTHER)
    assert world.state.office_messages.counts() == {"open": 2}
    world.state.office_messages.update_status("MSG-2001", "handled")
    assert world.state.office_messages.counts() == {"open": 1}


def test_a_message_is_not_a_work_order(world: World) -> None:
    leave(world)
    with world.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(WorkOrder)) == 0


def test_the_service_keeps_the_limit_it_was_built_with(world: World) -> None:
    service = OfficeMessageService(world.state.db, world.clock, 3)
    assert service.max_per_hour == 3
    assert OfficeMessageService(world.state.db, world.clock).max_per_hour == 5


def test_the_postgres_lock_key_differs_by_number_and_is_a_signed_64_bit_number() -> None:
    from receptionist.office_messages import _lock_key
    from receptionist.workorders import _lock_key as order_key

    assert _lock_key(CALLER) != _lock_key(OTHER)
    assert _lock_key(CALLER) != order_key(CALLER)
    assert -(2**63) <= _lock_key(CALLER) < 2**63


def old_database(path: Path) -> None:
    """A database made by the version before office messages: every table except the new one, and a ticket."""
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{path}")
    old = [table for table in Base.metadata.sorted_tables if table.name != "office_messages"]
    Base.metadata.create_all(engine, tables=old)
    engine.dispose()
    with sqlite3.connect(path) as raw:
        raw.execute(
            "insert into work_orders (phone, callback_phone, sms_phone, tenant_name, unit, category, urgency, action,"
            " description, safety_answers, status, needs_office, revision, sms_status, sms_attempts, created_at,"
            " updated_at) values ('+14155550100', '+14155550100', '', 'Maria Lopez', '4B', 'Pests', 'routine',"
            " 'next_day', 'Ants', '{}', 'open', 0, 1, 'pending', 0, '2026-12-01 10:00:00', '2026-12-01 10:00:00')"
        )


def tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as raw:
        return {row[0] for row in raw.execute("select name from sqlite_master where type = 'table'")}


def test_an_existing_sqlite_database_gets_the_new_table_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    assert "office_messages" not in tables(path)
    db = Database(f"sqlite:///{path}")
    try:
        assert "office_messages" in tables(path)
        with db.session() as session:
            [order] = list(session.scalars(select(WorkOrder)))
        assert order.ticket == "WO-1001"
        assert order.tenant_name == "Maria Lopez"
    finally:
        db.dispose()


def test_a_message_can_be_saved_in_a_database_that_was_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    db = Database(f"sqlite:///{path}")
    try:
        service = OfficeMessageService(db, FakeClock())
        made = service.create(phone=CALLER, name="Maria Lopez", topic="leasing", body="A lease question.")
        assert made.reference == "MSG-2001"
        assert service.get("MSG-2001") is not None
    finally:
        db.dispose()


def test_the_upgrade_adds_the_columns_and_the_indexes_of_the_model(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    db = Database(f"sqlite:///{path}")
    try:
        found = inspect(db.engine)
        assert {column["name"] for column in found.get_columns("office_messages")} == set(
            Base.metadata.tables["office_messages"].columns.keys()
        )
        assert {index["name"] for index in found.get_indexes("office_messages")} == {
            "ix_office_messages_phone",
            "ix_office_messages_status",
        }
    finally:
        db.dispose()


def test_opening_an_upgraded_database_again_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    first = Database(f"sqlite:///{path}")
    first.dispose()
    second = Database(f"sqlite:///{path}")
    try:
        OfficeMessageService(second, FakeClock()).create(phone="", name="Maria", topic="other", body="Hello.")
    finally:
        second.dispose()
    third = Database(f"sqlite:///{path}")
    try:
        with third.session() as session:
            assert session.scalar(select(func.count()).select_from(OfficeMessage)) == 1
            assert session.scalar(select(func.count()).select_from(WorkOrder)) == 1
    finally:
        third.dispose()


def test_a_serverless_database_creates_the_table_on_first_use(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    db = Database(f"sqlite:///{path}", serverless=True)
    try:
        assert "office_messages" not in tables(path)
        with db.session() as session:
            assert session.scalar(select(func.count()).select_from(OfficeMessage)) == 0
        assert "office_messages" in tables(path)
    finally:
        db.dispose()


def test_a_database_that_was_never_created_gets_every_table(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    db = Database(f"sqlite:///{path}")
    try:
        assert set(Base.metadata.tables) <= tables(path)
    finally:
        db.dispose()


def test_the_time_of_a_message_is_stored_and_read_back_in_utc(world: World) -> None:
    world.clock.set(datetime(2026, 12, 2, 23, 30, tzinfo=UTC))
    leave(world)
    found = rows(world)[0]
    assert found.created_at.tzinfo is not None
    assert found.created_at - datetime(2026, 12, 2, 23, 30, tzinfo=UTC) == timedelta(0)
