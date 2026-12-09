"""The tools of the tenant line: report_issue, check_my_request and the office transfer."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from receptionist.llm import ToolCall
from receptionist.models import WorkOrder
from receptionist.tools import CallContext, ToolBox, ToolOutcome
from receptionist.workorders import SAFETY_KEYS

from .conftest import CALLER, FRONT_DESK, ON_CALL, OTHER, World

AFTER_HOURS = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
SUNDAY = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)


def ctx(caller: str | None = CALLER) -> CallContext:
    return CallContext(call_id="call_test", caller=caller)


def issue(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "tenant_name": "Maria Lopez",
        "unit": "4B",
        "category": "Pests",
        "description": "Ants in the kitchen",
        "gas_smell": False,
        "carbon_monoxide_alarm": False,
        "water_near_outlets": False,
        "fire_or_smoke": False,
    }
    arguments.update(overrides)
    return arguments


async def run(
    world: World, name: str, arguments: dict[str, Any] | None = None, context: CallContext | None = None
) -> ToolOutcome:
    return await world.state.toolbox.run(context or ctx(), ToolCall("t1", name, arguments or {}))


def orders(world: World) -> list[WorkOrder]:
    with world.state.db.session() as session:
        return list(session.scalars(select(WorkOrder).order_by(WorkOrder.id)))


def test_the_tenant_line_offers_only_its_own_tools(world: World) -> None:
    names = [spec.name for spec in world.state.toolbox.specs]
    assert names == ["report_issue", "check_my_request", "leave_message", "transfer_to_front_desk", "end_call"]


def test_the_tenant_line_has_no_office_transfer_without_an_office_number(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, front_desk_number="")
    assert [spec.name for spec in world.state.toolbox.specs] == [
        "report_issue",
        "check_my_request",
        "leave_message",
        "end_call",
    ]


def test_report_issue_asks_for_every_safety_answer_as_a_boolean(world: World) -> None:
    spec = next(spec for spec in world.state.toolbox.specs if spec.name == "report_issue")
    schema = spec.parameters
    assert schema["additionalProperties"] is False
    for key in SAFETY_KEYS:
        assert key in schema["required"]
        assert schema["properties"][key]["type"] == "boolean"
    for key in ("tenant_name", "unit", "category", "description"):
        assert key in schema["required"]
    assert "callback_phone" not in schema["required"]


def test_the_category_choices_come_from_the_rules(make_world: Callable[..., World]) -> None:
    world = make_world(maintenance_rules="Roof leak:emergency:transfer; Pests:routine:next_day")
    spec = next(spec for spec in world.state.toolbox.specs if spec.name == "report_issue")
    assert spec.parameters["properties"]["category"]["enum"] == ["Roof leak", "Pests"]


def test_the_toolbox_needs_triage_rules(world: World) -> None:
    state = world.state
    with pytest.raises(ValueError, match="triage rules"):
        ToolBox(
            schedule=state.schedule,
            clock=state.clock,
            front_desk=None,
            default_country="+1",
            work_orders=state.work_orders,
            work_order_sms=state.work_order_sms,
            office_messages=state.office_messages,
            rules=(),
        )


@pytest.mark.anyio
async def test_long_arguments_are_refused(world: World) -> None:
    result = await run(world, "report_issue", issue(tenant_name="a" * 100))
    assert result.is_error
    assert orders(world) == []


def test_every_tool_spec_is_a_json_schema_object_without_identity_arguments(world: World) -> None:
    for spec in world.state.toolbox.specs:
        assert spec.parameters["type"] == "object"
        assert set(spec.parameters.get("required", [])) <= set(spec.parameters["properties"])
        assert "phone" not in spec.parameters["properties"]
        assert "ticket" not in spec.parameters["properties"]


@pytest.mark.anyio
async def test_a_routine_report_logs_a_ticket_and_does_not_transfer(world: World) -> None:
    context = ctx()
    result = await run(world, "report_issue", issue(), context)
    assert not result.is_error
    assert result.action is None
    assert result.transfer is None
    assert result.outcome == "reported"
    assert "WO-1001" in result.text
    assert "W O 1 0 0 1" in result.text
    assert "routine" in result.text
    assert "next business day" in result.text
    assert "on its way to the number the caller is calling from" in result.text
    assert context.tickets == ["WO-1001"]
    assert context.mutations == 1
    [row] = orders(world)
    assert (row.urgency, row.action, row.phone, row.callback_phone, row.call_id) == (
        "routine",
        "next_day",
        CALLER,
        CALLER,
        "call_test",
    )


@pytest.mark.anyio
async def test_the_ticket_text_goes_out_once_with_the_ticket_number(world: World) -> None:
    await run(world, "report_issue", issue())
    [request] = world.sms.requests
    assert request.to == CALLER
    assert request.template == "work_order_confirmation"
    assert request.parameters == {
        "tenant_name": "Maria Lopez",
        "business_name": "Cedar Court Apartments",
        "ticket_number": "WO-1001",
        "unit": "4B",
        "next_step": "The office will follow up on the next business day.",
    }
    assert request.idempotency_key == "workorder-WO-1001-r1"
    assert orders(world)[0].sms_status == "queued"


@pytest.mark.anyio
@pytest.mark.parametrize("key", SAFETY_KEYS)
async def test_each_safety_answer_of_yes_forces_an_emergency_and_the_transfer(world: World, key: str) -> None:
    result = await run(world, "report_issue", issue(category="Pests", **{key: True}))
    assert not result.is_error
    assert result.action == "transfer"
    assert result.transfer is not None
    assert result.transfer.number == ON_CALL
    assert result.transfer.label == "the on-call team"
    assert "911" in result.transfer.say
    assert "emergency" in result.text
    assert "safety question" in result.text
    [row] = orders(world)
    assert (row.urgency, row.action) == ("emergency", "transfer")
    assert f'"{key}": true' in row.safety_answers


@pytest.mark.anyio
async def test_a_yes_beats_a_routine_category_that_the_model_chose(world: World) -> None:
    result = await run(world, "report_issue", issue(category="Appliance or fixture", gas_smell=True))
    assert result.action == "transfer"
    assert orders(world)[0].urgency == "emergency"


@pytest.mark.anyio
async def test_an_emergency_category_transfers_even_when_every_answer_is_no(world: World) -> None:
    result = await run(world, "report_issue", issue(category="Active flooding"))
    assert result.action == "transfer"
    assert orders(world)[0].urgency == "emergency"


@pytest.mark.anyio
async def test_the_ticket_text_runs_next_to_the_transfer_not_before_it(world: World) -> None:
    result = await run(world, "report_issue", issue(gas_smell=True))
    assert world.sms.requests == []
    assert result.transfer is not None
    assert result.transfer.during is not None
    await result.transfer.during()
    assert [request.to for request in world.sms.requests] == [CALLER]


@pytest.mark.anyio
async def test_the_failed_transfer_flags_the_ticket_for_the_office(world: World) -> None:
    result = await run(world, "report_issue", issue(gas_smell=True))
    assert result.transfer is not None
    assert result.transfer.on_failure is not None
    assert orders(world)[0].needs_office is False
    await result.transfer.on_failure()
    row = orders(world)[0]
    assert row.needs_office is True
    assert row.needs_office_reason == "The transfer to the on-call team did not connect."
    assert "flagged for the office" in result.transfer.failed_text
    assert "911" in result.transfer.failed_text


@pytest.mark.anyio
@pytest.mark.parametrize("key", SAFETY_KEYS)
async def test_a_missing_safety_answer_logs_nothing(world: World, key: str) -> None:
    arguments = issue()
    del arguments[key]
    result = await run(world, "report_issue", arguments)
    assert result.is_error
    assert key in result.text
    assert orders(world) == []
    assert world.sms.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["no", "false", "yes", 0, 1, None, "", []])
async def test_a_safety_answer_must_be_a_real_true_or_false(world: World, value: object) -> None:
    result = await run(world, "report_issue", issue(gas_smell=value))
    assert result.is_error
    assert "true or false" in result.text
    assert orders(world) == []


@pytest.mark.anyio
async def test_an_unknown_category_is_refused_with_the_valid_list(world: World) -> None:
    result = await run(world, "report_issue", issue(category="Noisy neighbor"))
    assert result.is_error
    assert "'Noisy neighbor' is not one of the categories" in result.text
    for label in ("Gas smell or carbon monoxide alarm", "Fire, smoke or sparking", "Pests", "Lockout"):
        assert label in result.text
    assert orders(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("label", ["pests", "PESTS", "  Pests ", "clogged  SINK or toilet"])
async def test_a_category_matches_ignoring_case_and_spacing(world: World, label: str) -> None:
    result = await run(world, "report_issue", issue(category=label))
    assert not result.is_error
    assert orders(world)[0].category in {"Pests", "Clogged sink or toilet"}


@pytest.mark.anyio
async def test_a_partial_category_is_not_a_match(world: World) -> None:
    result = await run(world, "report_issue", issue(category="Clogged"))
    assert result.is_error
    assert orders(world) == []


@pytest.mark.anyio
async def test_a_dangerous_call_with_an_unknown_category_still_transfers(world: World) -> None:
    result = await run(world, "report_issue", issue(category="Strange smell", gas_smell=True))
    assert result.action == "transfer"
    [row] = orders(world)
    assert (row.urgency, row.category) == ("emergency", "Gas smell or carbon monoxide alarm")


@pytest.mark.anyio
async def test_a_dangerous_call_with_unusable_details_still_transfers_and_logs(world: World) -> None:
    result = await run(
        world,
        "report_issue",
        issue(tenant_name="1234", unit="<<>>", description="x", callback_phone="12", fire_or_smoke=True),
    )
    assert result.action == "transfer"
    [row] = orders(world)
    assert (row.tenant_name, row.unit) == ("Unknown caller", "Unknown")
    assert row.description == "Emergency reported by phone. The caller gave no usable details."
    assert (row.callback_phone, row.sms_phone) == (CALLER, "")
    assert row.urgency == "emergency"


@pytest.mark.anyio
async def test_a_dangerous_call_from_a_hidden_number_still_transfers(world: World) -> None:
    result = await run(world, "report_issue", issue(gas_smell=True), ctx(None))
    assert result.action == "transfer"
    [row] = orders(world)
    assert (row.phone, row.callback_phone) == ("", "")
    assert row.sms_status == "pending"


@pytest.mark.anyio
async def test_a_dangerous_call_keeps_the_details_that_were_good(world: World) -> None:
    await run(world, "report_issue", issue(tenant_name="Maria Lopez", unit="x" * 40, gas_smell=True))
    [row] = orders(world)
    assert row.tenant_name == "Maria Lopez"
    assert row.unit == "Unknown"
    assert row.description == "Ants in the kitchen"


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["", "A", "12345", "Maria <script>", "x" * 61])
async def test_a_bad_name_is_refused_when_nothing_is_dangerous(world: World, name: str) -> None:
    result = await run(world, "report_issue", issue(tenant_name=name))
    assert result.is_error
    assert orders(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("unit", ["", "<b>", "4B; drop", "u" * 41, "bit.ly/x", "4B.2", "https://x.co", "a@b"])
async def test_a_bad_unit_is_refused_when_nothing_is_dangerous(world: World, unit: str) -> None:
    result = await run(world, "report_issue", issue(unit=unit))
    assert result.is_error
    assert orders(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("description", ["", "ab", "d" * 501])
async def test_a_bad_description_is_refused_when_nothing_is_dangerous(world: World, description: str) -> None:
    result = await run(world, "report_issue", issue(description=description))
    assert result.is_error
    assert orders(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("number", ["12345", "+1415555", "call me", "+1 000 555 0100", "+14155550"])
async def test_a_callback_number_that_is_not_complete_is_refused(world: World, number: str) -> None:
    result = await run(world, "report_issue", issue(callback_phone=number))
    assert result.is_error
    assert "complete phone number" in result.text
    assert orders(world) == []
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_a_hidden_number_logs_the_ticket_and_sends_no_text(world: World) -> None:
    result = await run(world, "report_issue", issue(), ctx(None))
    assert not result.is_error
    assert "No text was sent" in result.text
    [row] = orders(world)
    assert (row.phone, row.callback_phone, row.sms_status) == ("", "", "skipped")
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_a_callback_number_from_the_model_is_a_note_and_never_receives_a_text(world: World) -> None:
    result = await run(world, "report_issue", issue(callback_phone="(415) 555-0111"))
    assert not result.is_error
    assert "Not logged yet" not in result.text
    assert "on its way to the number the caller is calling from" in result.text
    [row] = orders(world)
    assert (row.phone, row.callback_phone) == (CALLER, OTHER)
    assert [request.to for request in world.sms.requests] == [CALLER]


@pytest.mark.anyio
async def test_a_status_text_goes_to_the_caller_id_and_not_to_the_callback_note(world: World) -> None:
    await run(world, "report_issue", issue(callback_phone="+14155550111"))
    world.state.work_orders.update_status("WO-1001", "scheduled")
    world.state.work_order_sms.send("WO-1001")
    assert [request.to for request in world.sms.requests] == [CALLER, CALLER]
    assert world.sms.requests[1].template == "work_order_update"


@pytest.mark.anyio
async def test_a_hidden_number_with_a_callback_note_is_logged_and_gets_no_text(world: World) -> None:
    await run(world, "report_issue", issue(callback_phone="+14155550111"), ctx(None))
    [row] = orders(world)
    assert (row.phone, row.callback_phone) == ("", OTHER)
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_an_emergency_with_another_callback_note_transfers_and_texts_only_the_caller_id(world: World) -> None:
    result = await run(world, "report_issue", issue(callback_phone="+14155550111", gas_smell=True))
    assert result.action == "transfer"
    assert orders(world)[0].callback_phone == OTHER
    assert result.transfer is not None
    assert result.transfer.during is not None
    await result.transfer.during()
    assert [request.to for request in world.sms.requests] == [CALLER]


@pytest.mark.anyio
async def test_an_urgent_report_alerts_the_on_call_number_and_texts_the_tenant(world: World) -> None:
    result = await run(world, "report_issue", issue(category="No heat", description="The heat is off"))
    assert result.action is None
    assert "urgent" in result.text
    assert "on-call team is being alerted" in result.text
    destinations = {request.to: request for request in world.sms.requests}
    assert set(destinations) == {CALLER, ON_CALL}
    alert = destinations[ON_CALL]
    assert alert.template == "work_order_alert"
    assert alert.parameters["ticket_number"] == "WO-1001"
    assert alert.parameters["category"] == "No heat"
    assert alert.parameters["caller_id"] == CALLER
    assert alert.parameters["description"] == "The heat is off"
    assert "callback_phone" not in alert.parameters
    assert alert.idempotency_key == "workorder-WO-1001-alert-urgent"
    assert destinations[CALLER].parameters["next_step"] == "It is marked urgent for the on-call team."
    assert orders(world)[0].needs_office is False


@pytest.mark.anyio
async def test_a_failed_alert_flags_the_ticket_and_says_so(world: World) -> None:
    world.sms.errors.extend([RuntimeError("down"), RuntimeError("down")])
    result = await run(world, "report_issue", issue(category="Lockout"))
    assert "alert to the on-call team could not be sent" in result.text
    [row] = orders(world)
    assert row.needs_office is True
    assert row.needs_office_reason is not None


@pytest.mark.anyio
async def test_an_urgent_report_without_an_on_call_number_flags_the_ticket(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number="")
    result = await run(world, "report_issue", issue(category="No heat"))
    assert "could not be sent" in result.text
    [row] = orders(world)
    assert row.needs_office is True
    assert row.needs_office_reason == "Urgent ticket, and no on-call number is set."


@pytest.mark.anyio
async def test_a_second_report_joins_the_ticket_and_sends_no_second_text(world: World) -> None:
    context = ctx()
    await run(world, "report_issue", issue(), context)
    world.clock.advance(minutes=20)
    again = await run(world, "report_issue", issue(description="Now in the bathroom too"), context)
    assert "already has the open request" in again.text
    assert "No second ticket and no second text" in again.text
    assert len(orders(world)) == 1
    assert len(world.sms.requests) == 1
    assert "Now in the bathroom too" in orders(world)[0].description
    assert context.tickets == ["WO-1001"]
    assert context.mutations == 2


@pytest.mark.anyio
async def test_a_second_report_for_another_category_is_a_second_ticket(world: World) -> None:
    await run(world, "report_issue", issue())
    await run(world, "report_issue", issue(category="Clogged sink or toilet", description="Sink is slow"))
    assert [row.ticket for row in orders(world)] == ["WO-1001", "WO-1002"]
    assert len(world.sms.requests) == 2


@pytest.mark.anyio
async def test_a_second_report_after_the_window_is_a_second_ticket(world: World) -> None:
    await run(world, "report_issue", issue())
    world.clock.advance(minutes=121)
    await run(world, "report_issue", issue())
    assert len(orders(world)) == 2


@pytest.mark.anyio
async def test_a_dangerous_second_report_transfers_without_a_second_text(world: World) -> None:
    await run(world, "report_issue", issue())
    again = await run(world, "report_issue", issue(description="Now it smells of gas", gas_smell=True))
    assert again.action == "transfer"
    assert again.transfer is not None
    assert again.transfer.during is None
    assert len(orders(world)) == 1
    assert orders(world)[0].urgency == "emergency"
    assert len(world.sms.requests) == 1


@pytest.mark.anyio
async def test_an_emergency_goes_to_the_office_when_there_is_no_on_call_number_and_it_is_open(
    make_world: Callable[..., World],
) -> None:
    world = make_world(on_call_number="")
    result = await run(world, "report_issue", issue(gas_smell=True))
    assert result.action == "transfer"
    assert result.transfer is not None
    assert (result.transfer.number, result.transfer.label) == (FRONT_DESK, "the office")


@pytest.mark.anyio
async def test_an_emergency_with_nobody_to_take_it_is_logged_and_flagged(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number="")
    world.clock.set(AFTER_HOURS)
    result = await run(world, "report_issue", issue(gas_smell=True))
    assert result.action is None
    assert result.transfer is None
    assert "Nobody can be put through" in result.text
    assert "911" in result.text
    [row] = orders(world)
    assert row.urgency == "emergency"
    assert row.needs_office is True
    assert "no on-call number" in (row.needs_office_reason or "")
    assert len(world.sms.requests) == 1


@pytest.mark.anyio
async def test_an_emergency_with_no_numbers_at_all_is_logged_and_flagged(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number="", front_desk_number="")
    result = await run(world, "report_issue", issue(fire_or_smoke=True))
    assert result.action is None
    assert orders(world)[0].needs_office is True


@pytest.mark.anyio
async def test_the_on_call_number_takes_an_emergency_even_while_the_office_is_open(world: World) -> None:
    result = await run(world, "report_issue", issue(gas_smell=True))
    assert world.state.schedule.is_open(world.clock.now())
    assert result.transfer is not None
    assert result.transfer.number == ON_CALL


@pytest.mark.anyio
async def test_a_failed_ticket_text_keeps_the_ticket_and_says_so(world: World) -> None:
    world.sms.errors.append(RuntimeError("down"))
    result = await run(world, "report_issue", issue())
    assert not result.is_error
    assert "WO-1001" in result.text
    assert "The text could not be sent" in result.text
    assert "Do not offer to cancel" in result.text
    [row] = orders(world)
    assert row.sms_status == "failed"
    assert row.sms_attempts == 1
    assert row.sms_reason


@pytest.mark.anyio
async def test_a_call_cannot_send_more_than_three_texts(world: World) -> None:
    context = ctx()
    context.texts_sent = 3
    result = await run(world, "report_issue", issue(), context)
    assert "No text was sent" in result.text
    assert world.sms.requests == []
    assert len(orders(world)) == 1


@pytest.mark.anyio
async def test_a_tool_that_breaks_tells_the_model_what_to_say(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**_: object) -> None:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(world.state.work_orders, "report", boom)
    result = await run(world, "report_issue", issue())
    assert result.is_error
    assert "911" in result.text
    assert "front desk" not in result.text


@pytest.mark.anyio
async def test_arguments_that_could_not_be_read_are_reported(world: World) -> None:
    result = await world.state.toolbox.run(ctx(), ToolCall("t1", "report_issue", {}, error="Bad JSON."))
    assert result.is_error
    assert "Bad JSON." in result.text


@pytest.mark.anyio
async def test_check_my_request_lists_only_the_tickets_of_the_caller_number(world: World) -> None:
    await run(world, "report_issue", issue(unit="4B"))
    await run(
        world,
        "report_issue",
        issue(unit="9Z", callback_phone="+14155550111", description="Secret of another tenant"),
        ctx(OTHER),
    )
    mine = await run(world, "check_my_request")
    assert "WO-1001" in mine.text
    assert "WO-1002" not in mine.text
    assert "9Z" not in mine.text
    assert mine.outcome == "checked"
    theirs = await run(world, "check_my_request", context=ctx(OTHER))
    assert "WO-1002" in theirs.text
    assert "WO-1001" not in theirs.text


@pytest.mark.anyio
async def test_a_ticket_number_in_the_arguments_never_reaches_another_tenants_ticket(world: World) -> None:
    await run(
        world,
        "report_issue",
        issue(unit="9Z", callback_phone="+14155550111"),
        ctx(OTHER),
    )
    result = await run(world, "check_my_request", {"ticket": "WO-1001", "phone": OTHER, "unit": "9Z"})
    assert "WO-1001" not in result.text
    assert "no maintenance requests" in result.text


@pytest.mark.anyio
async def test_a_stranger_with_no_tickets_hears_that_there_are_none(world: World) -> None:
    result = await run(world, "check_my_request")
    assert not result.is_error
    assert "There are no maintenance requests from the number the caller is calling from" in result.text


@pytest.mark.anyio
async def test_a_hidden_number_cannot_look_anything_up(world: World) -> None:
    await run(world, "report_issue", issue())
    result = await run(world, "check_my_request", context=ctx(None))
    assert result.is_error
    assert "hidden" in result.text
    assert "WO-1001" not in result.text


@pytest.mark.anyio
async def test_check_my_request_names_the_status_and_the_category(world: World) -> None:
    await run(world, "report_issue", issue(category="Lockout", description="Locked out of my unit"))
    world.state.work_orders.update_status("WO-1001", "scheduled")
    result = await run(world, "check_my_request")
    assert "unit 4B, Lockout, urgent, scheduled, logged Dec 2, 2026" in result.text
    assert "W O 1 0 0 1" in result.text


@pytest.mark.anyio
async def test_a_closed_ticket_is_reported_as_the_latest_when_none_are_open(world: World) -> None:
    await run(world, "report_issue", issue())
    world.state.work_orders.update_status("WO-1001", "resolved")
    result = await run(world, "check_my_request")
    assert "There are no open requests" in result.text
    assert "resolved" in result.text


@pytest.mark.anyio
async def test_only_the_first_five_open_tickets_are_read_out(make_world: Callable[..., World]) -> None:
    world = make_world(max_tickets_per_number_per_hour=100)
    for index in range(7):
        await run(world, "report_issue", issue(unit=f"{index + 1}A"))
    result = await run(world, "check_my_request")
    assert "7 open request(s)" in result.text
    assert "Showing the first 5 of 7" in result.text
    assert result.text.count("unit ") == 5


@pytest.mark.anyio
async def test_the_default_limit_is_five_new_tickets_an_hour_for_one_number(world: World) -> None:
    for index in range(5):
        assert not (await run(world, "report_issue", issue(unit=f"{index + 1}A"))).is_error
    texts = len(world.sms.requests)
    refused = await run(world, "report_issue", issue(unit="6A"))
    assert refused.is_error
    assert "most requests that one number may make in an hour" in refused.text
    assert len(orders(world)) == 5
    assert len(world.sms.requests) == texts


@pytest.mark.anyio
async def test_a_number_over_the_limit_gets_no_new_ticket_and_no_text_while_others_are_served(
    make_world: Callable[..., World],
) -> None:
    world = make_world(max_tickets_per_number_per_hour=1)
    await run(world, "report_issue", issue(unit="1A"))
    texts = len(world.sms.requests)
    refused = await run(world, "report_issue", issue(unit="2A", category="No heat"))
    assert refused.is_error
    assert len(orders(world)) == 1
    assert len(world.sms.requests) == texts
    served = await run(world, "report_issue", issue(unit="2A"), ctx(OTHER))
    assert not served.is_error


@pytest.mark.anyio
async def test_an_emergency_over_the_limit_still_transfers_and_sends_no_text(
    make_world: Callable[..., World],
) -> None:
    world = make_world(max_tickets_per_number_per_hour=1)
    await run(world, "report_issue", issue(unit="1A"))
    texts = len(world.sms.requests)
    result = await run(world, "report_issue", issue(unit="2A", gas_smell=True))
    assert not result.is_error
    assert result.action == "transfer"
    assert result.transfer is not None
    assert result.transfer.number == ON_CALL
    assert result.transfer.during is None
    assert "no text is sent" in result.text
    assert len(orders(world)) == 2
    assert len(world.sms.requests) == texts


@pytest.mark.anyio
async def test_the_office_transfer_works_while_the_office_is_open(world: World) -> None:
    result = await run(world, "transfer_to_front_desk")
    assert result.action == "transfer"
    assert result.transfer is not None
    assert (result.transfer.number, result.transfer.label) == (FRONT_DESK, "the office")
    assert result.transfer.on_failure is None


@pytest.mark.anyio
@pytest.mark.parametrize("moment", [AFTER_HOURS, SUNDAY])
async def test_the_office_transfer_is_refused_when_the_office_is_closed(world: World, moment: datetime) -> None:
    world.clock.set(moment)
    result = await run(world, "transfer_to_front_desk")
    assert result.is_error
    assert result.action is None
    assert "The office is closed now" in result.text
    assert "Take a message" in result.text
    assert "report_issue" in result.text
    assert "Monday: 9:00 AM to 5:00 PM" in result.text


@pytest.mark.anyio
async def test_the_office_transfer_is_refused_on_a_closed_date(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, closed_dates="2026-12-02")
    result = await run(world, "transfer_to_front_desk")
    assert result.is_error


@pytest.mark.anyio
async def test_the_office_transfer_is_refused_at_closing_time_to_the_minute(world: World) -> None:
    world.clock.set(datetime(2026, 12, 2, 22, 0, tzinfo=UTC))
    assert (await run(world, "transfer_to_front_desk")).is_error
    world.clock.set(datetime(2026, 12, 2, 21, 59, tzinfo=UTC))
    assert (await run(world, "transfer_to_front_desk")).action == "transfer"


@pytest.mark.anyio
async def test_an_unknown_tool_name_lists_the_tenant_tools(world: World) -> None:
    result = await run(world, "nonsense")
    assert "report_issue, check_my_request, leave_message, transfer_to_front_desk, end_call" in result.text


@pytest.mark.anyio
async def test_end_call_still_ends_the_call(world: World) -> None:
    assert (await run(world, "end_call")).action == "end"
