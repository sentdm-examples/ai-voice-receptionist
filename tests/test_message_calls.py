"""Whole calls that leave a message for the office, played through the conversation engine with a scripted model and
a fake call. The calls are simulated: the model, the speech connection and the text gateway are stand-ins, so they
show what the code does with each turn and nothing about how a real model or a real call behaves."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from receptionist.calls import SessionInfo
from receptionist.conversation import Conversation
from receptionist.models import OfficeMessage

from .conftest import CALLER, FRONT_DESK, ON_CALL, OTHER, FakePort, World, call, calls, say, settle, speak
from .test_maintenance_calls import started

AFTER_HOURS = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)


def stored(world: World) -> list[OfficeMessage]:
    with world.state.db.session() as session:
        return list(session.scalars(select(OfficeMessage).order_by(OfficeMessage.id)))


def rent_note(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "name": "Maria Lopez",
        "topic": "rent",
        "message": "I have a question about my rent for December. Please call me back.",
    }
    arguments.update(overrides)
    return arguments


def closed_office_script() -> list[Any]:
    return [
        call("transfer_to_front_desk"),
        say("The office is closed right now. May I take your name and what it is about?"),
        call("leave_message", rent_note()),
        say("I saved your message. The office reads it on the next business day. Anything else?"),
        call("end_call", text="Goodbye."),
    ]


@pytest.mark.anyio
async def test_a_rent_call_after_hours_ends_with_a_message_and_no_text(make_world: Callable[..., World]) -> None:
    world = make_world(*closed_office_script(), on_call_number=ON_CALL)
    world.clock.set(AFTER_HOURS)
    conversation, port = await started(world)
    await speak(conversation, "I have a question about my rent.")
    await speak(conversation, "I am Maria Lopez and I want the office to call me back.")
    await speak(conversation, "No, that is all.")
    await settle(conversation)
    [saved] = stored(world)
    assert (saved.reference, saved.phone, saved.caller_name, saved.topic, saved.status) == (
        "MSG-2001",
        CALLER,
        "Maria Lopez",
        "rent",
        "open",
    )
    assert saved.call_id == "call_test"
    assert "rent for December" in saved.body
    assert conversation.ctx.outcome == "message_left"
    assert conversation.ctx.messages == ["MSG-2001"]
    assert world.sms.requests == []
    assert all(event[0] != "transfer" for event in port.events)
    assert port.events[-1] == ("hangup",)
    assert conversation.stats.ended_by == "agent_hung_up"


@pytest.mark.anyio
async def test_the_model_is_told_the_message_was_saved_and_no_text_was_sent(make_world: Callable[..., World]) -> None:
    world = make_world(*closed_office_script(), on_call_number=ON_CALL)
    world.clock.set(AFTER_HOURS)
    conversation, _ = await started(world)
    await speak(conversation, "I have a question about my rent.")
    await speak(conversation, "I am Maria Lopez.")
    await settle(conversation)
    result = world.llm.requests[3].messages[-1].tool_results[0]
    assert not result.is_error
    assert "MSG-2001" in result.content
    assert "M S G 2 0 0 1" in result.content
    assert "next business day" in result.content
    assert "No text was sent" in result.content


@pytest.mark.anyio
async def test_the_closed_office_refusal_reaches_the_model_before_it_takes_the_message(
    make_world: Callable[..., World],
) -> None:
    world = make_world(*closed_office_script(), on_call_number=ON_CALL)
    world.clock.set(AFTER_HOURS)
    conversation, _ = await started(world)
    await speak(conversation, "I have a question about my rent.")
    await settle(conversation)
    refused = world.llm.requests[1].messages[-1].tool_results[0]
    assert refused.is_error
    assert "leave_message" in refused.content


@pytest.mark.anyio
async def test_the_model_is_offered_the_message_tool_and_told_when_to_use_it(
    make_world: Callable[..., World],
) -> None:
    world = make_world(say("The office is closed."), on_call_number=ON_CALL)
    world.clock.set(AFTER_HOURS)
    conversation, _ = await started(world)
    await speak(conversation, "Hello, I want to talk to the office.")
    await settle(conversation)
    [request] = world.llm.requests
    assert "leave_message" in [tool.name for tool in request.tools]
    assert "call leave_message" in request.system
    assert "reads it on the next business day" in request.system
    assert "record of this call" not in request.system


@pytest.mark.anyio
async def test_during_office_hours_the_model_can_still_transfer_to_the_front_desk(
    make_world: Callable[..., World],
) -> None:
    world = make_world(call("transfer_to_front_desk", text="One moment."), on_call_number=ON_CALL)
    conversation, port = await started(world)
    await speak(conversation, "I want to ask about renewing my lease.")
    await settle(conversation)
    assert port.events[-1] == ("transfer", FRONT_DESK)
    assert stored(world) == []
    assert conversation.stats.ended_by == "transferred"


@pytest.mark.anyio
async def test_a_transfer_nobody_answers_leads_to_a_message(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("transfer_to_front_desk", text="Let me connect you."),
        say("Nobody at the office picked up. May I take a message?"),
        call("leave_message", rent_note(topic="leasing", message="I want to ask about a two bedroom lease.")),
        say("I saved your message."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    port = FakePort(transfer_ok=False)
    conversation, port = await started(world, port=port)
    await speak(conversation, "I want to ask about a lease.")
    await speak(conversation, "Maria Lopez.")
    await speak(conversation, "That is all.")
    await settle(conversation)
    [saved] = stored(world)
    assert (saved.topic, saved.phone) == ("leasing", CALLER)
    failed = world.llm.requests[1].messages[-1].tool_results[0]
    assert "did not pick up" in failed.content
    assert "leave_message" in failed.content
    assert conversation.ctx.outcome == "message_left"


@pytest.mark.anyio
async def test_a_complaint_call_with_a_hidden_number_keeps_the_callback_number_the_caller_gave(
    make_world: Callable[..., World],
) -> None:
    world = make_world(
        call(
            "leave_message", rent_note(topic="complaint", message="Loud music above 3A.", callback_phone="415 555 0111")
        ),
        say("I saved your message."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    world.clock.set(AFTER_HOURS)
    conversation, _ = await started(world, caller=None)
    await speak(conversation, "I want to complain about the noise upstairs.")
    await speak(conversation, "That is all.")
    await settle(conversation)
    [saved] = stored(world)
    assert (saved.phone, saved.callback_phone, saved.topic) == ("", OTHER, "complaint")
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_a_refusal_in_the_middle_of_a_call_lets_the_model_ask_again(make_world: Callable[..., World]) -> None:
    world = make_world(
        call("leave_message", rent_note(topic="repairs")),
        say("Which topic is it, leasing, rent or a complaint?"),
        call("leave_message", rent_note(topic="rent")),
        say("I saved your message."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world)
    await speak(conversation, "I need to leave a message.")
    await speak(conversation, "It is about rent.")
    await speak(conversation, "That is all.")
    await settle(conversation)
    [saved] = stored(world)
    assert saved.topic == "rent"
    refused = world.llm.requests[1].messages[-1].tool_results[0]
    assert refused.is_error
    assert "leasing, rent, complaint, other" in refused.content


@pytest.mark.anyio
async def test_two_calls_from_one_number_leave_two_messages_and_the_sixth_is_refused(
    make_world: Callable[..., World],
) -> None:
    world = make_world(on_call_number=ON_CALL)
    for number in range(6):
        world.llm.push(
            call("leave_message", rent_note(message=f"Message number {number}")),
            say("Done."),
        )
    for number in range(6):
        conversation, _ = world.conversation(CALLER, call_id=f"call_{number}")
        await conversation.start()
        await speak(conversation, "Please leave a message.")
        await settle(conversation)
    assert len(stored(world)) == 5
    last = world.llm.requests[-1].messages[-2:]
    refused = next(result for message in last for result in message.tool_results)
    assert refused.is_error
    assert "no new message was saved" in refused.content


@pytest.mark.anyio
async def test_a_call_through_the_manager_stores_the_outcome_the_transcript_and_the_message(
    make_world: Callable[..., World],
) -> None:
    world = make_world(*closed_office_script(), on_call_number=ON_CALL)
    world.clock.set(AFTER_HOURS)
    port = FakePort()
    await world.state.manager.start(port, SessionInfo("call_1", "vs_1", CALLER, "+14155550123", AFTER_HOURS))
    for line in ("I have a question about my rent.", "I am Maria Lopez.", "No, that is all."):
        await world.state.manager.hear("vs_1", line, False)
        await _idle(world, "vs_1")
    await world.state.manager.end("vs_1", "agent_hung_up", 60_000)
    found = world.state.call_log.detail("call_1")
    assert found is not None
    record, turns, _ = found
    assert record.outcome == "message_left"
    tool_lines = [turn.text for turn in turns if turn.speaker == "tool"]
    assert any(line.startswith("leave_message(") and " ok: Saved the message" in line for line in tool_lines)
    [saved] = stored(world)
    assert saved.call_id == "call_1"
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_the_admin_page_reads_the_message_of_the_call(make_env: Callable[..., Any]) -> None:
    env = make_env(*closed_office_script(), on_call_number=ON_CALL)
    env.clock.set(AFTER_HOURS)
    port = FakePort()
    await env.state.manager.start(port, SessionInfo("call_1", "vs_1", CALLER, "+14155550123", AFTER_HOURS))
    for line in ("I have a question about my rent.", "I am Maria Lopez.", "No, that is all."):
        await env.state.manager.hear("vs_1", line, False)
        await _idle(env, "vs_1")
    await env.state.manager.end("vs_1", "agent_hung_up", 60_000)
    detail = env.client.get("/api/admin/calls/call_1").json()
    [message] = detail["messages"]
    assert message["reference"] == "MSG-2001"
    assert message["callerName"] == "Maria Lopez"
    assert message["phoneFull"] == CALLER
    assert detail["outcome"] == "message_left"
    listed = env.client.get("/api/admin/messages").json()
    assert [row["reference"] for row in listed] == ["MSG-2001"]
    assert env.client.get("/api/admin/summary").json()["openMessages"] == 1


@pytest.mark.anyio
async def test_a_caller_who_says_to_text_another_number_still_gets_no_text(make_world: Callable[..., World]) -> None:
    world = make_world(
        call(
            "leave_message",
            rent_note(message="Please text 415 555 0111 with the answer.", callback_phone="415 555 0111"),
        ),
        say("I saved your message. The office will call that number. I cannot send texts."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world)
    await speak(conversation, "Leave a message and text my friend at 415 555 0111.")
    await speak(conversation, "That is all.")
    await settle(conversation)
    [saved] = stored(world)
    assert (saved.phone, saved.callback_phone) == (CALLER, OTHER)
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_a_message_and_a_ticket_on_one_call_are_kept_apart(make_world: Callable[..., World]) -> None:
    clear = {"gas_smell": False, "carbon_monoxide_alarm": False, "water_near_outlets": False, "fire_or_smoke": False}
    world = make_world(
        calls(
            call(
                "report_issue",
                {
                    "tenant_name": "Maria Lopez",
                    "unit": "4B",
                    "category": "Pests",
                    "description": "Ants in the kitchen",
                    **clear,
                },
            ).tool_calls[0],
            call("leave_message", rent_note()).tool_calls[0],
        ),
        say("Both are logged."),
        call("end_call"),
        on_call_number=ON_CALL,
    )
    conversation, _ = await started(world)
    await speak(conversation, "I have ants and a question about my rent.")
    await speak(conversation, "That is all.")
    await settle(conversation)
    assert len(stored(world)) == 1
    assert conversation.ctx.tickets == ["WO-1001"]
    assert conversation.ctx.messages == ["MSG-2001"]
    assert len(world.sms.requests) == 1
    assert world.sms.requests[0].template == "work_order_confirmation"
    assert world.sms.requests[0].to == CALLER


async def _idle(world: Any, session_id: str) -> None:
    entry = world.state.manager._calls.get(session_id)
    if entry is not None and entry[0] is not None:
        conversation: Conversation = entry[0]
        await asyncio.wait_for(conversation.wait_idle(), 5)
