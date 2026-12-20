from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from receptionist.calllog import CallEventData, call_event_from_document
from receptionist.calls import SessionInfo
from receptionist.llm import ToolCall
from receptionist.models import Call
from receptionist.tools import CallContext

from .conftest import CALLER, FRONT_DESK, ON_CALL, OTHER, FakePort, World, call, say

STARTED = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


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


def info(session: str = "vs_1", call_id: str = "call_1", caller: str | None = CALLER) -> SessionInfo:
    return SessionInfo(call_id, session, caller, "+14155550123", STARTED)


def stored(world: World, call_id: str = "call_1") -> Call:
    with world.state.db.session() as session:
        found = session.get(Call, call_id)
    assert found is not None
    return found


async def until(predicate: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), 5)


@pytest.mark.anyio
async def test_starting_a_call_saves_the_caller_and_the_greeting(world: World) -> None:
    port = FakePort()
    await world.state.manager.start(port, info())
    record = stored(world)
    assert (record.from_number, record.to_number, record.mode, record.status) == (
        CALLER,
        "+14155550123",
        "agent",
        "in_progress",
    )
    assert world.state.manager.active == 1
    transcript = world.state.call_log.detail("call_1")
    assert transcript is not None
    assert [(t.speaker, t.text) for t in transcript[1]] == [("agent", port.said[0])]
    await world.state.manager.end("vs_1", "caller_hung_up")


@pytest.mark.anyio
@pytest.mark.parametrize("caller", [None, "not a number", "+1415", ""])
async def test_a_caller_that_is_not_a_phone_number_is_stored_as_unknown(world: World, caller: str | None) -> None:
    await world.state.manager.start(FakePort(), info(caller=caller))
    assert stored(world).from_number is None
    await world.state.manager.end("vs_1", "caller_hung_up")


@pytest.mark.anyio
async def test_ending_a_call_records_the_reason_and_frees_the_place_in_the_count(world: World) -> None:
    await world.state.manager.start(FakePort(), info())
    await world.state.manager.end("vs_1", "caller_hung_up", 42_000)
    record = stored(world)
    assert (record.status, record.end_reason, record.duration_seconds) == ("completed", "caller_hung_up", 42)
    assert record.ended_at is not None
    assert world.state.manager.active == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("caller_hung_up", "completed"),
        ("agent_hung_up", "completed"),
        ("transferred", "completed"),
        ("max_duration", "completed"),
        ("agent_unreachable", "failed"),
        ("balance_exhausted", "failed"),
        ("something_new", "failed"),
    ],
)
async def test_an_unknown_end_reason_counts_as_failed(world: World, reason: str, status: str) -> None:
    await world.state.manager.start(FakePort(), info())
    await world.state.manager.end("vs_1", reason)
    assert stored(world).status == status


@pytest.mark.anyio
async def test_a_transferred_call_is_marked_transferred(world: World) -> None:
    await world.state.manager.start(FakePort(), info())
    await world.state.manager.end("vs_1", "transferred")
    assert stored(world).outcome == "transferred"


@pytest.mark.anyio
async def test_a_lost_session_is_marked_failed_with_its_own_reason(world: World) -> None:
    await world.state.manager.start(FakePort(), info())
    await world.state.manager.lost("vs_1")
    record = stored(world)
    assert (record.status, record.end_reason) == ("failed", "session_lost")
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_ending_or_losing_an_unknown_session_does_nothing(world: World) -> None:
    await world.state.manager.end("vs_unknown", "caller_hung_up")
    await world.state.manager.lost("vs_unknown")
    await world.state.manager.hear("vs_unknown", "hello", False)
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_the_transcript_keeps_both_sides_and_the_tool_lines(world: World) -> None:
    world.llm.push(call("check_my_request"), say("There is nothing open."))
    port = FakePort()
    await world.state.manager.start(port, info())
    await world.state.manager.hear("vs_1", "what happened to my request", False)
    await until(lambda: "There is nothing open." in port.said)
    await world.state.manager.end("vs_1", "caller_hung_up")
    found = world.state.call_log.detail("call_1")
    assert found is not None
    record, turns, events = found
    assert [t.speaker for t in turns] == ["agent", "caller", "tool", "agent"]
    assert turns[1].text == "what happened to my request"
    assert turns[2].text.startswith("check_my_request() ok: There are no maintenance requests")
    assert len(turns[2].text) <= 400
    assert record.turns == 1
    assert [e.event for e in events] == ["session.start", "session.end"]


@pytest.mark.anyio
async def test_a_logged_request_sets_the_call_outcome(world: World) -> None:
    world.llm.push(call("report_issue", issue()), say("Logged."))
    port = FakePort()
    await world.state.manager.start(port, info())
    await world.state.manager.hear("vs_1", "ants in the kitchen, Maria Lopez in 4B", False)
    await until(lambda: "Logged." in port.said)
    await world.state.manager.end("vs_1", "caller_hung_up")
    assert stored(world).outcome == "reported"


@pytest.mark.anyio
async def test_a_refused_request_leaves_the_outcome_empty(world: World) -> None:
    world.llm.push(call("report_issue", issue(unit="!!")), say("I need a real unit number."))
    port = FakePort()
    await world.state.manager.start(port, info())
    await world.state.manager.hear("vs_1", "unit bang bang", False)
    await until(lambda: "I need a real unit number." in port.said)
    await world.state.manager.end("vs_1", "caller_hung_up")
    assert stored(world).outcome is None


@pytest.mark.anyio
async def test_a_transcript_that_cannot_be_saved_does_not_break_the_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(world.state.call_log, "add_turn", broken)
    world.llm.push(say("Hello there."))
    port = FakePort()
    await world.state.manager.start(port, info())
    await world.state.manager.hear("vs_1", "hello", False)
    await until(lambda: "Hello there." in port.said)
    await world.state.manager.end("vs_1", "caller_hung_up")


@pytest.mark.anyio
async def test_a_call_that_cannot_be_saved_at_the_start_is_still_answered(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("database locked")

    monkeypatch.setattr(world.state.call_log, "session_started", broken)
    port = FakePort()
    await world.state.manager.start(port, info())
    assert len(port.said) == 1
    await world.state.manager.end("vs_1", "caller_hung_up")


@pytest.mark.anyio
async def test_calls_over_the_limit_are_turned_away_with_a_transfer(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=2, on_call_number="")
    ports = [FakePort() for _ in range(3)]
    for index, port in enumerate(ports):
        await world.state.manager.start(port, info(f"vs_{index}", f"call_{index}", f"+1415555010{index}"))
    assert world.state.manager.active == 2
    assert ports[2].said == ["We are very busy at the moment. Let me put you through to the front desk."]
    assert ports[2].events[-1] == ("transfer", FRONT_DESK)
    assert all("very busy" not in text for port in ports[:2] for text in port.said)
    await world.state.manager.end("vs_2", "transferred")
    assert stored(world, "call_2").end_reason == "transferred"
    turns = world.state.call_log.detail("call_2")
    assert turns is not None
    assert [(t.speaker, t.text) for t in turns[1]] == [("agent", ports[2].said[0])]
    assert world.state.manager.active == 2


@pytest.mark.anyio
async def test_a_turned_away_call_without_anyone_to_take_it_gets_a_goodbye(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=1, front_desk_number="", on_call_number="")
    await world.state.manager.start(FakePort(), info("vs_1", "call_1"))
    port = FakePort()
    await world.state.manager.start(port, info("vs_2", "call_2", OTHER))
    assert port.said == ["We are very busy at the moment. Please call back in a few minutes. Goodbye."]
    assert port.kinds()[-1] == "hangup"


@pytest.mark.anyio
async def test_a_failed_transfer_of_a_turned_away_call_ends_with_a_hangup(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=1)
    await world.state.manager.start(FakePort(), info("vs_1", "call_1"))
    port = FakePort(transfer_ok=False)
    await world.state.manager.start(port, info("vs_2", "call_2", OTHER))
    assert port.kinds() == ["say", "transfer", "hangup"]


@pytest.mark.anyio
async def test_a_place_frees_up_when_a_call_ends(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=1)
    await world.state.manager.start(FakePort(), info("vs_1", "call_1"))
    await world.state.manager.end("vs_1", "caller_hung_up")
    port = FakePort()
    await world.state.manager.start(port, info("vs_2", "call_2", OTHER))
    assert "very busy" not in " ".join(port.said)
    assert world.state.manager.active == 1


@pytest.mark.anyio
async def test_shutting_down_ends_every_live_call(world: World) -> None:
    for index in range(3):
        await world.state.manager.start(FakePort(), info(f"vs_{index}", f"call_{index}", f"+1415555010{index}"))
    await world.state.manager.shutdown()
    assert world.state.manager.active == 0
    assert {stored(world, f"call_{i}").end_reason for i in range(3)} == {"shutdown"}


@pytest.mark.anyio
async def test_each_call_keeps_its_own_context_and_history(world: World) -> None:
    ports = [FakePort(), FakePort()]
    world.llm.push(say("Hello first line."), say("Hello second line."))
    await world.state.manager.start(ports[0], info("vs_1", "call_1", CALLER))
    await world.state.manager.start(ports[1], info("vs_2", "call_2", OTHER))
    await world.state.manager.hear("vs_1", "hi", False)
    await until(lambda: "Hello first line." in ports[0].said)
    await world.state.manager.hear("vs_2", "hello", False)
    await until(lambda: "Hello second line." in ports[1].said)
    assert "ends in 0100" in world.llm.requests[0].system
    assert "ends in 0111" in world.llm.requests[1].system
    assert world.llm.requests[1].messages[-1].text == "hello"
    await world.state.manager.shutdown()


def event(name: str, **payload: Any) -> dict[str, Any]:
    return {
        "field": "call",
        "event": name,
        "timestamp": "2026-12-02T15:00:00Z",
        "payload": {"call_id": "call_1", **payload},
    }


def test_a_call_event_is_read_from_the_documented_payload() -> None:
    data = call_event_from_document(
        event(
            "call.completed",
            number="+14155550123",
            mode="agent",
            agent_id="agent_1",
            updated_at="2026-12-02T15:02:05Z",
            duration_seconds=123,
            price=0.02,
        ),
        STARTED,
    )
    assert data == CallEventData(
        "call_1",
        "call.completed",
        datetime(2026, 12, 2, 15, 2, 5, tzinfo=UTC),
        "+14155550123",
        "agent",
        "agent_1",
        123,
        None,
    )


def test_a_call_event_falls_back_to_the_envelope_time_and_ignores_a_bad_duration() -> None:
    data = call_event_from_document(event("call.failed", reason="agent_busy", duration_seconds=True), STARTED)
    assert data is not None
    assert data.at == datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    assert data.reason == "agent_busy"
    assert data.duration_seconds is None


@pytest.mark.parametrize(
    "document",
    [
        {"field": "call", "event": "call.recording_ready", "payload": {"call_id": "c"}},
        {"field": "call", "event": "call.completed", "payload": {"call_id": ""}},
        {"field": "call", "event": "call.completed", "payload": {}},
        {"field": "call", "event": "call.completed", "payload": "text"},
        {"field": "call", "event": "", "payload": {"call_id": "c"}},
    ],
)
def test_call_events_that_cannot_be_used_are_skipped(document: dict[str, Any]) -> None:
    assert call_event_from_document(document, STARTED) is None


@pytest.mark.anyio
async def test_a_session_that_starts_after_the_webhook_keeps_the_later_status(world: World) -> None:
    with world.state.db.session() as session:
        data = CallEventData("call_1", "call.completed", STARTED, "+14155550123", "agent", None, 30, None)
        world.state.call_log.apply_event(session, data)
        session.commit()
    world.state.call_log.session_started("call_1", "vs_1", CALLER, None, STARTED)
    record = stored(world)
    assert (record.status, record.from_number, record.session_id) == ("completed", CALLER, "vs_1")
    with world.state.db.session() as session:
        assert len(list(session.scalars(select(Call)))) == 1


@pytest.mark.anyio
async def test_calls_over_the_limit_go_to_the_on_call_team_first(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=1)
    await world.state.manager.start(FakePort(), info("vs_1", "call_1"))
    port = FakePort()
    await world.state.manager.start(port, info("vs_2", "call_2", OTHER))
    assert port.said == ["We are very busy at the moment. Let me put you through to the on-call team."]
    assert port.events[-1] == ("transfer", ON_CALL)


SCHEDULE = "Mon-Thu:+12125550100; Fri-Sun:+12125550101"
MON_NUMBER = "+12125550100"
FRI_NUMBER = "+12125550101"
FRIDAY = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
MONDAY = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


@pytest.mark.anyio
@pytest.mark.parametrize(("moment", "number"), [(FRIDAY, FRI_NUMBER), (MONDAY, MON_NUMBER)])
async def test_a_call_over_the_limit_transfers_to_the_weekday_number(
    make_world: Callable[..., World], moment: datetime, number: str
) -> None:
    world = make_world(max_concurrent_calls=1, on_call_schedule=SCHEDULE)
    world.clock.set(moment)
    await world.state.manager.start(FakePort(), info("vs_1", "call_1"))
    port = FakePort()
    await world.state.manager.start(port, info("vs_2", "call_2", OTHER))
    assert port.said == ["We are very busy at the moment. Let me put you through to the on-call team."]
    assert port.events[-1] == ("transfer", number)
    assert world.state.manager.fallback() == (number, "the on-call team")
    assert world.state.manager.limits().front_desk == number


def test_a_day_without_a_schedule_entry_uses_the_on_call_fallback(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, on_call_schedule="Fri-Sun:+12125550101")
    world.clock.set(FRIDAY)
    assert world.state.manager.fallback() == (FRI_NUMBER, "the on-call team")
    world.clock.set(MONDAY)
    assert world.state.manager.fallback() == (ON_CALL, "the on-call team")


@pytest.mark.anyio
@pytest.mark.parametrize(("moment", "number"), [(FRIDAY, FRI_NUMBER), (MONDAY, MON_NUMBER)])
async def test_an_emergency_transfer_matches_the_scheduled_number(
    make_world: Callable[..., World], moment: datetime, number: str
) -> None:
    world = make_world(on_call_schedule=SCHEDULE)
    world.clock.set(moment)
    request = ToolCall("t1", "report_issue", issue(gas_smell=True))
    result = await world.state.toolbox.run(CallContext(call_id="call_x", caller=CALLER), request)
    assert result.transfer is not None
    assert result.transfer.number == number
    assert result.transfer.label == "the on-call team"
