"""Whole calls on the tenant line, played through the conversation engine with a scripted model and a fake call.

These calls are simulated. The model, the speech connection and the text gateway are stand-ins, so they show what the
code does with each turn and nothing about how a real model or a real call behaves.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from receptionist.calls import SessionInfo
from receptionist.conversation import CallEnded, Conversation
from receptionist.llm import LLMError
from receptionist.models import WorkOrder

from .conftest import CALLER, FRONT_DESK, ON_CALL, OTHER, FakePort, World, call, say, settle, speak
from .maintenance import report

AFTER_HOURS = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
ALL_CLEAR = {"gas_smell": False, "carbon_monoxide_alarm": False, "water_near_outlets": False, "fire_or_smoke": False}


def issue(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "tenant_name": "Maria Lopez",
        "unit": "4B",
        "category": "Clogged sink or toilet",
        "description": "The kitchen sink is clogged",
        **ALL_CLEAR,
    }
    arguments.update(overrides)
    return arguments


def log_ticket(world: World, phone: str = CALLER) -> None:
    report(world, phone=phone, callback=phone)


def orders(world: World) -> list[WorkOrder]:
    with world.state.db.session() as session:
        return list(session.scalars(select(WorkOrder).order_by(WorkOrder.id)))


class HangsUpDuringTransfer(FakePort):
    async def transfer(self, number: str) -> bool:
        self.events.append(("transfer", number))
        raise CallEnded


class TransferThatNeverConnects(FakePort):
    def __init__(self) -> None:
        super().__init__()
        self.ringing = asyncio.Event()

    async def transfer(self, number: str) -> bool:
        self.events.append(("transfer", number))
        self.ringing.set()
        await asyncio.Event().wait()
        return False


async def started(
    world: World, caller: str | None = CALLER, port: FakePort | None = None
) -> tuple[Conversation, FakePort]:
    conversation, port = world.conversation(caller, port)
    await conversation.start()
    return conversation, port


@pytest.mark.anyio
async def test_the_greeting_says_it_is_an_ai_and_where_to_go_in_danger(world: World) -> None:
    conversation, port = await started(world)
    await settle(conversation)
    assert port.said[0].startswith("Thank you for calling Cedar Court Apartments.")
    assert "AI assistant" in port.said[0]
    assert "911" in port.said[0]


@pytest.mark.anyio
async def test_a_tenant_reports_a_clogged_sink_and_gets_a_ticket_by_text(make_world: Callable[..., World]) -> None:
    world = make_world(
        say("First a quick safety check. Do you smell gas, hear an alarm, see water near outlets or see fire?"),
        call("report_issue", issue()),
        say("Your ticket is W O 1 0 0 1. The office will follow up on the next business day. Anything else?"),
        call("end_call", text="Goodbye."),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world)
    await speak(conversation, "Hi, my kitchen sink is clogged.")
    await speak(conversation, "No to all of those. I am Maria Lopez in 4B, use this number.")
    await speak(conversation, "No, that is all.")
    await settle(conversation)
    assert port.kinds() == ["say", "say", "say", "say", "hangup"]
    assert "W O 1 0 0 1" in port.said[2]
    [row] = orders(world)
    assert (row.ticket, row.urgency, row.status, row.unit, row.phone) == ("WO-1001", "routine", "open", "4B", CALLER)
    [text] = world.sms.requests
    assert (text.to, text.template, text.parameters["ticket_number"]) == (CALLER, "work_order_confirmation", "WO-1001")
    assert conversation.ctx.outcome == "reported"
    assert conversation.stats.ended_by == "agent_hung_up"


@pytest.mark.anyio
async def test_the_model_is_told_the_tenant_rules_and_offered_the_tenant_tools(
    make_world: Callable[..., World],
) -> None:
    world = make_world(say("Do you smell gas?"), on_call_number=ON_CALL)
    conversation, _ = await started(world)
    await speak(conversation, "My heat is out.")
    await settle(conversation)
    [request] = world.llm.requests
    assert [tool.name for tool in request.tools] == [
        "report_issue",
        "check_my_request",
        "leave_message",
        "transfer_to_front_desk",
        "end_call",
    ]
    assert "You are an AI assistant" in request.system
    assert "Never decide that a dangerous call can wait" in request.system
    assert "Clogged sink or toilet" in request.system
    assert "The office is open right now." in request.system


@pytest.mark.parametrize("description", ["I smell gas near the stove", "I smell gas\x00 near the stove"])
@pytest.mark.anyio
async def test_a_gas_smell_gets_one_safety_line_and_a_transfer_to_the_on_call_number(
    make_world: Callable[..., World],
    description: str,
) -> None:
    world = make_world(
        say("Is there a gas smell, a carbon monoxide alarm, water near outlets or fire?"),
        call("report_issue", issue(category="Pests", description=description, gas_smell=True)),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world)
    await speak(conversation, "I think there is a gas smell in my apartment.")
    await speak(conversation, "Yes, it is gas, I am Maria Lopez in 4B.")
    await settle(conversation)
    assert port.kinds() == ["say", "say", "say", "transfer"]
    assert "leave the building and call 911" in port.said[2]
    assert port.events[-1] == ("transfer", ON_CALL)
    assert conversation.stats.ended_by == "transferred"
    assert conversation.ctx.outcome == "transferred"
    [row] = orders(world)
    assert row.description == "I smell gas near the stove"
    assert (row.urgency, row.action, row.category, row.needs_office) == ("emergency", "transfer", "Pests", False)
    assert [text.to for text in world.sms.requests] == [CALLER]


@pytest.mark.anyio
async def test_a_model_that_says_routine_still_cannot_stop_the_transfer(make_world: Callable[..., World]) -> None:
    world = make_world(
        call(
            "report_issue",
            issue(category="Appliance or fixture", description="Outlet is sparking", fire_or_smoke=True),
            text="That sounds minor, I will log it as routine.",
        ),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world)
    await speak(conversation, "The outlet by my bed is sparking.")
    await settle(conversation)
    assert ("transfer", ON_CALL) in port.events
    assert orders(world)[0].urgency == "emergency"
    assert any("call 911" in line for line in port.said)


@pytest.mark.anyio
async def test_an_emergency_from_a_hidden_number_is_still_put_through(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("report_issue", issue(callback_phone="+14155550111", gas_smell=True)),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world, caller=None)
    await speak(conversation, "I smell gas.")
    await settle(conversation)
    assert port.events[-1] == ("transfer", ON_CALL)
    [row] = orders(world)
    assert row.phone == ""


@pytest.mark.anyio
async def test_when_the_on_call_transfer_does_not_connect_the_ticket_is_flagged_and_the_call_goes_on(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("report_issue", issue(gas_smell=True)),
        say(
            "I could not reach the on-call team, but the office has been told. Please call 911 if anyone is in danger."
        ),
        call("end_call", text="Stay safe."),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world, port=FakePort(transfer_ok=False))
    await speak(conversation, "There is a gas smell in the hallway.")
    await speak(conversation, "Okay, thank you.")
    await settle(conversation)
    assert ("transfer", ON_CALL) in port.events
    assert port.events[-1] == ("hangup",)
    [row] = orders(world)
    assert row.needs_office is True
    assert row.needs_office_reason == "The transfer to the on-call team did not connect."
    told = world.llm.requests[1].messages[-1].tool_results[0]
    assert told.is_error
    assert "did not connect" in told.content
    assert "911" in told.content
    assert conversation.stats.ended_by == "agent_hung_up"
    assert len(world.sms.requests) == 1


@pytest.mark.anyio
async def test_a_caller_who_hangs_up_while_the_transfer_rings_leaves_a_flagged_ticket(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("report_issue", issue(carbon_monoxide_alarm=True)),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world, port=HangsUpDuringTransfer())
    await speak(conversation, "My carbon monoxide alarm is going off.")
    await settle(conversation)
    [row] = orders(world)
    assert row.needs_office is True


@pytest.mark.anyio
async def test_a_call_that_ends_while_the_transfer_rings_still_flags_the_ticket(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("report_issue", issue(fire_or_smoke=True)),
        on_call_number=ON_CALL,
    )
    port = TransferThatNeverConnects()
    conversation, _ = await started(world, port=port)
    await conversation.hear("There is smoke coming from the outlet.")
    await asyncio.wait_for(port.ringing.wait(), 5)
    await conversation.finish("caller_hung_up")
    [row] = orders(world)
    assert row.needs_office is True


@pytest.mark.anyio
async def test_a_caller_who_hangs_up_before_the_safety_line_is_said_leaves_a_flagged_ticket(
    make_world: Callable[..., World],
) -> None:
    port = FakePort()
    world = make_world(
        call("report_issue", issue(water_near_outlets=True)),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world, port=port)
    port.close()
    await speak(conversation, "Water is pouring over the outlets.")
    await settle(conversation)
    [row] = orders(world)
    assert row.needs_office is True


@pytest.mark.anyio
async def test_a_text_that_fails_during_an_emergency_does_not_delay_or_stop_the_transfer(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("report_issue", issue(gas_smell=True)),
        on_call_number=ON_CALL,
    )
    world.sms.errors.append(RuntimeError("down"))
    conversation, port = await started(world)
    await speak(conversation, "Gas!")
    await settle(conversation)
    assert port.events[-1] == ("transfer", ON_CALL)
    [row] = orders(world)
    assert row.sms_status == "failed"
    assert row.needs_office is False


@pytest.mark.anyio
async def test_a_tenant_checks_on_a_request_by_their_own_number(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("check_my_request"),
        say("You have one open request, ticket W O 1 0 0 1 for unit 4B. It is scheduled."),
        call("end_call", text="Goodbye."),
        on_call_number=ON_CALL,
    )
    log_ticket(world)
    world.state.work_orders.update_status("WO-1001", "scheduled")
    conversation, port = await started(world)
    await speak(conversation, "I called about ants yesterday. Where is that request?")
    await speak(conversation, "Thanks, that is all.")
    await settle(conversation)
    result = world.llm.requests[1].messages[-1].tool_results[0]
    assert "WO-1001" in result.content
    assert "scheduled" in result.content
    assert port.events[-1] == ("hangup",)
    assert conversation.ctx.outcome == "checked"


@pytest.mark.anyio
async def test_another_tenant_asking_about_the_same_ticket_learns_nothing(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("check_my_request", {"ticket": "WO-1001"}),
        say("I cannot find a request for this number."),
        on_call_number=ON_CALL,
    )
    log_ticket(world)
    conversation, _ = await started(world, caller=OTHER)
    await speak(conversation, "What is the status of ticket W O 1 0 0 1?")
    await settle(conversation)
    result = world.llm.requests[1].messages[-1].tool_results[0]
    assert "WO-1001" not in result.content
    assert "Maria" not in result.content
    assert "no maintenance requests" in result.content


@pytest.mark.anyio
async def test_a_leasing_question_in_office_hours_is_transferred_to_the_office(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("transfer_to_front_desk", text="That is a question for the office. One moment."),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world)
    await speak(conversation, "I want to ask about renewing my lease.")
    await settle(conversation)
    assert port.events[-1] == ("transfer", FRONT_DESK)
    assert conversation.stats.ended_by == "transferred"
    assert orders(world) == []


@pytest.mark.anyio
async def test_a_rent_question_after_hours_gets_a_message_and_no_transfer(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("transfer_to_front_desk"),
        say("The office is closed. May I take your name and number for a message?"),
        say("I have your message. The office will call you on the next business day. Goodbye."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    world.clock.set(AFTER_HOURS)
    conversation, port = await started(world)
    await speak(conversation, "I have a question about my rent.")
    await speak(conversation, "I am Maria Lopez, call me back at 415 555 0100.")
    await speak(conversation, "Thanks.")
    await settle(conversation)
    assert all(event[0] != "transfer" for event in port.events)
    refused = world.llm.requests[1].messages[-1].tool_results[0]
    assert refused.is_error
    assert "The office is closed now" in refused.content
    assert "The office is closed right now." in world.llm.requests[1].system
    assert port.events[-1] == ("hangup",)


@pytest.mark.anyio
async def test_when_the_model_fails_the_call_goes_to_the_on_call_team(make_world: Callable[..., World]) -> None:
    world = make_world(
        LLMError("timeout", "The language model did not answer."),
        on_call_number=ON_CALL,
    )
    conversation, port = await started(world)
    await speak(conversation, "There is water everywhere.")
    await settle(conversation)
    assert "Let me put you through to the on-call team." in port.said[-1]
    assert port.events[-1] == ("transfer", ON_CALL)


@pytest.mark.anyio
async def test_a_failing_model_goes_to_the_front_desk_when_there_is_no_on_call_number(
    make_world: Callable[..., World],
) -> None:
    world = make_world(LLMError("timeout", "Slow."), on_call_number="")
    conversation, port = await started(world)
    await speak(conversation, "Help.")
    await settle(conversation)
    assert "Let me put you through to the front desk." in port.said[-1]
    assert port.events[-1] == ("transfer", FRONT_DESK)


@pytest.mark.anyio
async def test_a_busy_line_sends_a_tenant_to_the_on_call_team(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, max_concurrent_calls=1)
    first = FakePort()
    now = world.clock.now()
    await world.state.manager.start(first, SessionInfo("call_a", "vs_a", CALLER, "+14155550123", now))
    second = FakePort()
    await world.state.manager.start(second, SessionInfo("call_b", "vs_b", OTHER, "+14155550123", now))
    assert second.kinds() == ["say", "transfer"]
    assert "put you through to the on-call team" in second.said[0]
    assert second.events[-1] == ("transfer", ON_CALL)
    await world.state.manager.shutdown()


@pytest.mark.anyio
async def test_two_problems_in_one_call_make_two_tickets(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("report_issue", issue(category="Pests", description="Ants in the kitchen")),
        call("report_issue", issue(description="Bathroom sink is clogged too")),
        say("Both are logged."),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world)
    await speak(conversation, "I have ants and also a clogged sink.")
    await settle(conversation)
    assert [row.ticket for row in orders(world)] == ["WO-1001", "WO-1002"]
    assert conversation.ctx.tickets == ["WO-1001", "WO-1002"]
    assert len(world.sms.requests) == 2


@pytest.mark.anyio
async def test_the_same_report_said_twice_in_one_call_makes_one_ticket_and_one_text(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call("report_issue", issue()),
        call("report_issue", issue()),
        say("It is logged."),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world)
    await speak(conversation, "My sink is clogged. Did you get that? My sink is clogged.")
    await settle(conversation)
    assert len(orders(world)) == 1
    assert len(world.sms.requests) == 1
    assert "No second ticket" in world.llm.requests[2].messages[-1].tool_results[0].content
