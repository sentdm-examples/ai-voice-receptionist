"""BROWSER_CALL_TEXT_NUMBER: the ticket texts of a call from the admin page go to a number the operator chose."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, inspect, select

from receptionist.calls import SessionInfo
from receptionist.config import ConfigError, Settings, load_settings
from receptionist.db import Database
from receptionist.llm import ToolCall
from receptionist.models import Base, WorkOrder
from receptionist.schedule import RuleViolation
from receptionist.tools import ToolOutcome

from .conftest import CALLER, OTHER, Env, FakePort, World
from .maintenance import GAS, report, stored
from .test_maintenance_tools import issue

VOICE = "+14155550123"
BROWSER_TEXT = "+14155550177"
STARTED = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
ROUTES = "/api/admin/work-orders"


def from_page(world: World, session: str = "vs_1") -> Any:
    """The context of a call from the admin page: the voice number is the caller ID and the number that was called."""
    return world.state.manager._calls[session][0].ctx  # type: ignore[union-attr]


async def start(world: World, caller: str | None, called: str | None = VOICE, session: str = "vs_1") -> Any:
    await world.state.manager.start(FakePort(), SessionInfo(f"call_{session}", session, caller, called, STARTED))
    return from_page(world, session)


async def run_report(world: World, ctx: Any, **overrides: Any) -> ToolOutcome:
    return await world.state.toolbox.run(ctx, ToolCall("t1", "report_issue", issue(**overrides)))


def orders(world: World) -> list[WorkOrder]:
    with world.state.db.session() as session:
        return list(session.scalars(select(WorkOrder).order_by(WorkOrder.id)))


# Settings


def test_the_setting_is_empty_by_default() -> None:
    assert Settings(_env_file=None).browser_call_text_number == ""


def test_a_valid_number_is_kept_as_written() -> None:
    assert Settings(_env_file=None, browser_call_text_number=BROWSER_TEXT).browser_call_text_number == BROWSER_TEXT


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_number_means_none(blank: str) -> None:
    assert Settings(_env_file=None, browser_call_text_number=blank).browser_call_text_number == ""


@pytest.mark.parametrize("number", ["415-555-0177", "14155550177", "+1415", "not a number", "+0123456789"])
def test_a_bad_number_is_refused_with_a_plain_message(number: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(browser_call_text_number=number)
    message = str(error.value)
    assert message.startswith(
        "BROWSER_CALL_TEXT_NUMBER: The browser call text number must be a full international number"
    )
    assert "Value error" not in message


def test_the_error_suggests_the_full_number() -> None:
    with pytest.raises(ConfigError, match=r"Did you mean \+14155550177\?"):
        load_settings(browser_call_text_number="415-555-0177")


# The rule


@pytest.mark.parametrize(
    ("caller", "called", "expected"),
    [
        (VOICE, VOICE, BROWSER_TEXT),
        (CALLER, VOICE, ""),
        (OTHER, VOICE, ""),
        (None, VOICE, ""),
        (None, None, ""),
        (VOICE, None, ""),
        (VOICE, CALLER, ""),
    ],
)
def test_only_a_call_to_its_own_number_gets_the_override(
    make_world: Callable[..., World], caller: str | None, called: str | None, expected: str
) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    assert world.state.manager.text_recipient(caller, called) == expected


def test_nothing_is_overridden_when_the_setting_is_empty(world: World) -> None:
    assert world.state.manager.text_recipient(VOICE, VOICE) == ""


@pytest.mark.anyio
async def test_a_call_from_the_admin_page_texts_the_configured_number(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, VOICE)
    assert (ctx.caller, ctx.text_phone) == (VOICE, BROWSER_TEXT)
    result = await run_report(world, ctx)
    assert not result.is_error
    [row] = orders(world)
    assert (row.phone, row.text_phone, row.text_to) == (VOICE, BROWSER_TEXT, BROWSER_TEXT)
    assert [request.to for request in world.sms.requests] == [BROWSER_TEXT]
    assert stored(world, row.ticket).sms_status == "queued"


@pytest.mark.anyio
async def test_a_real_caller_is_texted_at_the_caller_id_even_with_the_setting(
    make_world: Callable[..., World],
) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, CALLER)
    assert ctx.text_phone == ""
    await run_report(world, ctx)
    [row] = orders(world)
    assert (row.phone, row.text_phone, row.text_to) == (CALLER, "", CALLER)
    assert [request.to for request in world.sms.requests] == [CALLER]


@pytest.mark.anyio
async def test_a_call_from_the_admin_page_without_the_setting_texts_the_caller_id(world: World) -> None:
    ctx = await start(world, VOICE)
    await run_report(world, ctx)
    [row] = orders(world)
    assert (row.phone, row.text_phone) == (VOICE, "")
    assert [request.to for request in world.sms.requests] == [VOICE]


@pytest.mark.anyio
async def test_a_hidden_caller_id_still_gets_no_text(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, None, called=None)
    assert ctx.text_phone == ""
    result = await run_report(world, ctx)
    assert not result.is_error
    [row] = orders(world)
    assert (row.phone, row.text_phone, row.text_to) == ("", "", "")
    assert world.sms.requests == []
    assert row.sms_status == "skipped"


@pytest.mark.anyio
async def test_a_hidden_caller_id_with_a_forced_override_still_gets_no_text(
    make_world: Callable[..., World],
) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, None)
    ctx.text_phone = BROWSER_TEXT
    await run_report(world, ctx)
    [row] = orders(world)
    assert (row.phone, row.text_phone) == ("", "")
    assert world.sms.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize(
    "extra",
    [
        {"text_phone": OTHER},
        {"sms_phone": OTHER},
        {"recipient": OTHER},
        {"to": OTHER},
        {"phone": OTHER},
        {"caller_id": OTHER},
        {"callback_phone": OTHER},
        {"text_phone": ""},
        {"text_phone": None},
    ],
)
async def test_the_model_cannot_choose_the_recipient(
    make_world: Callable[..., World], own: bool, extra: dict[str, Any]
) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, VOICE if own else CALLER)
    result = await run_report(world, ctx, **extra)
    assert not result.is_error
    [row] = orders(world)
    expected = BROWSER_TEXT if own else CALLER
    assert row.text_to == expected
    assert row.text_phone == (BROWSER_TEXT if own else "")
    assert row.sms_phone == ""
    assert [request.to for request in world.sms.requests] == [expected]


@pytest.mark.anyio
async def test_an_emergency_from_the_admin_page_texts_the_configured_number_too(
    make_world: Callable[..., World],
) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, VOICE)
    result = await run_report(world, ctx, category="Gas smell or carbon monoxide alarm", gas_smell=True)
    assert result.action == "transfer"
    [row] = orders(world)
    assert (row.urgency, row.phone, row.text_to) == ("emergency", VOICE, BROWSER_TEXT)


# The service


def test_the_service_refuses_a_bad_text_number(world: World) -> None:
    with pytest.raises(RuleViolation) as error:
        report(world, text_phone="415-555-0177")
    assert error.value.code == "invalid_number"
    assert orders(world) == []


def test_the_service_refuses_a_text_number_without_a_caller_id(world: World) -> None:
    with pytest.raises(RuleViolation):
        report(world, phone="", callback="", category="Active flooding", safety=GAS, text_phone=BROWSER_TEXT)
    assert orders(world) == []


# Unchanged rules: duplicates, own number access and the hourly cap all work on the caller ID


@pytest.mark.anyio
async def test_a_repeat_report_from_the_admin_page_joins_the_open_ticket(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    ctx = await start(world, VOICE)
    await run_report(world, ctx)
    await run_report(world, ctx, description="Ants again, more of them")
    [row] = orders(world)
    assert row.text_to == BROWSER_TEXT
    assert "Ants again" in row.description


def test_the_override_number_is_no_key_for_the_duplicate_rule(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    first = report(world, phone=VOICE, text_phone=BROWSER_TEXT, call_id="call_a")
    second = report(world, phone=BROWSER_TEXT, call_id="call_b")
    assert first.created
    assert second.created
    assert first.work_order.ticket != second.work_order.ticket


@pytest.mark.anyio
async def test_check_my_request_matches_the_caller_id_only(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT)
    page = await start(world, VOICE)
    await run_report(world, page)
    mine = await world.state.toolbox.run(page, ToolCall("t2", "check_my_request", {}))
    assert "WO-1001" in mine.text
    assert BROWSER_TEXT not in mine.text
    phone = await start(world, BROWSER_TEXT, session="vs_2")
    other = await world.state.toolbox.run(phone, ToolCall("t3", "check_my_request", {}))
    assert "WO-1001" not in other.text


def test_the_hourly_cap_counts_the_caller_id_and_not_the_override(make_world: Callable[..., World]) -> None:
    world = make_world(browser_call_text_number=BROWSER_TEXT, max_tickets_per_number_per_hour=2)
    units = ["1A", "2A", "3A"]
    for unit in units[:2]:
        report(world, phone=VOICE, text_phone=BROWSER_TEXT, unit=unit)
    with pytest.raises(RuleViolation) as error:
        report(world, phone=VOICE, text_phone=BROWSER_TEXT, unit=units[2])
    assert error.value.code == "too_many_requests"
    assert report(world, phone=BROWSER_TEXT, unit="1A").created


# Status updates, resend and the admin API


def test_a_status_update_text_goes_to_the_stored_recipient(make_env: Callable[..., Env]) -> None:
    env = make_env(browser_call_text_number="+14155550166")
    order = report(env, phone=VOICE, text_phone=BROWSER_TEXT).work_order
    env.state.work_order_sms.send(order.ticket)
    response = env.client.post(f"{ROUTES}/{order.ticket}/status", json={"status": "in_progress"})
    assert response.status_code == 200
    assert [request.to for request in env.sms.requests] == [BROWSER_TEXT, BROWSER_TEXT]
    assert env.sms.requests[1].template == "work_order_update"


def test_a_resend_goes_to_the_stored_recipient(make_env: Callable[..., Env]) -> None:
    env = make_env()
    order = report(env, phone=VOICE, text_phone=BROWSER_TEXT).work_order
    env.sms.errors.append(RuntimeError("down"))
    env.state.work_order_sms.send(order.ticket)
    assert env.sms.requests == []
    response = env.client.post(f"{ROUTES}/{order.ticket}/resend-text")
    assert response.status_code == 200
    assert response.json()["smsStatus"] == "queued"
    assert [request.to for request in env.sms.requests] == [BROWSER_TEXT]


def test_a_stored_recipient_that_went_bad_is_skipped(env: Env) -> None:
    order = report(env, phone=VOICE, text_phone=BROWSER_TEXT).work_order
    with env.state.db.session() as session:
        row = session.get(WorkOrder, order.id)
        assert row is not None
        row.text_phone = "415-555"
        session.commit()
    assert env.state.work_order_sms.send(order.ticket).skipped
    assert env.sms.requests == []
    response = env.client.post(f"{ROUTES}/{order.ticket}/resend-text")
    assert response.status_code == 409
    assert response.json()["code"] == "no_number"


def test_the_admin_api_does_not_show_the_override_number(env: Env) -> None:
    order = report(env, phone=VOICE, text_phone=BROWSER_TEXT).work_order
    env.state.work_order_sms.send(order.ticket)
    detail = env.client.get(f"{ROUTES}/{order.ticket}")
    listing = env.client.get(ROUTES)
    for response in (detail, listing):
        assert BROWSER_TEXT not in response.text
        assert "textPhone" not in response.text
    assert detail.json()["phone"].endswith(VOICE[-4:])
    assert detail.json()["phoneFull"] == VOICE


# Upgrade of an existing database


def old_database(path: Path) -> None:
    """A database made before the column existed: all tables, with the column dropped, and a ticket."""
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    with sqlite3.connect(path) as raw:
        raw.execute("alter table work_orders drop column text_phone")
        raw.execute(
            "insert into work_orders (phone, callback_phone, sms_phone, tenant_name, unit, category, urgency, action,"
            " description, safety_answers, status, needs_office, revision, sms_status, sms_attempts, created_at,"
            " updated_at) values ('+14155550100', '+14155550100', '', 'Maria Lopez', '4B', 'Pests', 'routine',"
            " 'next_day', 'Ants', '{}', 'open', 0, 1, 'pending', 0, '2026-12-01 10:00:00', '2026-12-01 10:00:00')"
        )


def columns(path: Path) -> set[str]:
    with sqlite3.connect(path) as raw:
        return {row[1] for row in raw.execute("pragma table_info(work_orders)")}


def test_an_existing_sqlite_database_gets_the_column_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    assert "text_phone" not in columns(path)
    db = Database(f"sqlite:///{path}")
    try:
        assert "text_phone" in columns(path)
        with db.session() as session:
            [order] = list(session.scalars(select(WorkOrder)))
        assert (order.ticket, order.text_phone, order.text_to) == ("WO-1001", "", "+14155550100")
        assert {column["name"] for column in inspect(db.engine).get_columns("work_orders")} >= {"text_phone"}
    finally:
        db.dispose()


def test_a_ticket_can_be_saved_in_an_upgraded_database_and_a_second_start_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old_database(path)
    for _ in range(2):
        db = Database(f"sqlite:///{path}")
        db.dispose()
    db = Database(f"sqlite:///{path}")
    try:
        with db.session() as session:
            session.add(
                WorkOrder(
                    phone=VOICE,
                    text_phone=BROWSER_TEXT,
                    callback_phone="",
                    tenant_name="Maria Lopez",
                    unit="5C",
                    category="Pests",
                    urgency="routine",
                    action="next_day",
                    description="Ants",
                )
            )
            session.commit()
            saved = list(session.scalars(select(WorkOrder).order_by(WorkOrder.id)))
        assert [(order.ticket, order.text_to) for order in saved] == [
            ("WO-1001", "+14155550100"),
            ("WO-1002", BROWSER_TEXT),
        ]
    finally:
        db.dispose()


def test_a_new_row_without_the_column_in_raw_sql_still_works(tmp_path: Path) -> None:
    """A tool that inserts the old way, as the older tests do, still gets the empty default."""
    path = tmp_path / "new.db"
    db = Database(f"sqlite:///{path}")
    db.dispose()
    with sqlite3.connect(path) as raw:
        raw.execute(
            "insert into work_orders (phone, callback_phone, sms_phone, tenant_name, unit, category, urgency, action,"
            " description, safety_answers, status, needs_office, revision, sms_status, sms_attempts, created_at,"
            " updated_at) values ('+14155550100', '', '', 'Maria', '4B', 'Pests', 'routine', 'next_day', 'Ants',"
            " '{}', 'open', 0, 1, 'pending', 0, '2026-12-01 10:00:00', '2026-12-01 10:00:00')"
        )
        [(value,)] = raw.execute("select text_phone from work_orders")
    assert value == ""
