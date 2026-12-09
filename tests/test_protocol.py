"""The real Sent Voice Agents SDK, connected to a local server that speaks sent.voice.v1 as Sent does."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from http import HTTPStatus

import pytest
from sentdm_voice_agents import Refused

from receptionist.llm import Completion, Message
from receptionist.voice import AgentStatus, ReceptionistAgent

from .conftest import AGENT_ID, CALLER, FRONT_DESK, OTHER, World, call, say
from .voice_server import VoiceServer, voice_server

KEY = "sent-protocol-test-key"
ISSUE = {
    "tenant_name": "Maria Lopez",
    "unit": "4B",
    "category": "Pests",
    "description": "Ants in the kitchen",
    "gas_smell": False,
    "carbon_monoxide_alarm": False,
    "water_near_outlets": False,
    "fire_or_smoke": False,
}
TOKEN_1 = "vsr_example_token_000000000000000001"
TOKEN_2 = "vsr_example_token_000000000000000002"


def agent_for(world: World, server: VoiceServer, status: AgentStatus | None = None) -> ReceptionistAgent:
    return ReceptionistAgent(
        api_key=KEY, agent_id=AGENT_ID, manager=world.state.manager, status=status or AgentStatus(), url=server.url
    )


@asynccontextmanager
async def serving(agent: ReceptionistAgent) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(agent.run())
    try:
        yield task
    finally:
        agent.stop()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


def stored_call(world: World, call_id: str = "call_1") -> tuple[str, str | None, str | None, list[tuple[str, str]]]:
    found = world.state.call_log.detail(call_id)
    assert found is not None
    record, turns, _events = found
    return record.status, record.end_reason, record.outcome, [(t.speaker, t.text) for t in turns]


@pytest.mark.anyio
async def test_the_agent_connects_as_documented(world: World) -> None:
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        assert peer.authorization == f"Bearer {KEY}"
        assert f"agent_id={AGENT_ID}" in peer.path
        assert KEY not in peer.path
        assert peer.subprotocol == "sent.voice.v1"


@pytest.mark.anyio
async def test_a_scripted_call_plays_through_to_a_ticket_and_a_text(world: World) -> None:
    world.llm.push(
        say("Do you smell gas, hear an alarm, see water near outlets or see fire?"),
        call("report_issue", ISSUE, text="One moment."),
        say("Your ticket is W O 1 0 0 1. A text is on its way."),
        call("end_call", text="Thank you for calling. Goodbye."),
    )
    status = AgentStatus()
    async with voice_server() as server, serving(agent_for(world, server, status)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        greeting = await peer.expect("agent.say")
        assert greeting["session_id"] == "vs_1"
        assert greeting["text"].startswith("Thank you for calling Cedar Court Apartments.")
        await peer.said("vs_1", "There are ants in my kitchen")
        assert "smell gas" in (await peer.expect("agent.say"))["text"]
        await peer.said("vs_1", "No to all. Maria Lopez in 4B, use this number")
        assert (await peer.expect("agent.say"))["text"] == "One moment."
        assert "A text is on its way" in (await peer.expect("agent.say"))["text"]
        await peer.said("vs_1", "no, that is all")
        assert (await peer.expect("agent.say"))["text"] == "Thank you for calling. Goodbye."
        hangup = await peer.expect("tool.call")
        assert (hangup["name"], hangup.get("arguments") or {}) == ("hangup", {})
        await peer.answer_tool(hangup)
        await peer.end("vs_1", "agent_hung_up", 41000)
        await until(lambda: stored_call(world)[1] == "agent_hung_up")

    assert status.state == "connected"
    state, reason, outcome, transcript = stored_call(world)
    assert (state, reason, outcome) == ("completed", "agent_hung_up", "reported")
    assert transcript[0][0] == "agent"
    assert ("caller", "There are ants in my kitchen") in transcript
    assert world.sms.requests[0].to == CALLER
    [order] = world.state.work_orders.find_open(CALLER)
    assert order.call_id == "call_1"
    assert order.sms_status == "queued"
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_the_agent_answers_every_heartbeat(world: World) -> None:
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.send(type="ping", ts=1792411215000)
        pong = await peer.expect("pong")
        assert pong["ts"] == 1792411215000


@pytest.mark.anyio
async def test_a_transfer_goes_to_the_front_desk_number_in_the_documented_frame(world: World) -> None:
    world.llm.push(call("transfer_to_front_desk", text="Of course. One moment."))
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.said("vs_1", "I want to talk to a person")
        assert (await peer.expect("agent.say"))["text"] == "Of course. One moment."
        transfer = await peer.expect("tool.call")
        assert transfer["name"] == "transfer"
        assert transfer["arguments"] == {"to": {"kind": "number", "value": FRONT_DESK}}
        await peer.answer_tool(transfer)
        await peer.end("vs_1", "transferred")
        await until(lambda: stored_call(world)[1] == "transferred")
    assert stored_call(world)[2] == "transferred"


@pytest.mark.anyio
async def test_a_transfer_that_does_not_connect_keeps_the_assistant_on_the_line(world: World) -> None:
    world.llm.push(
        call("transfer_to_front_desk", text="Let me connect you."), say("The front desk is busy. I can still help.")
    )
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.said("vs_1", "a person please")
        await peer.expect("agent.say")
        await peer.answer_tool(await peer.expect("tool.call"), ok=False)
        assert (await peer.expect("agent.say"))["text"] == "The front desk is busy. I can still help."
        assert peer.of_type("tool.call")[0]["name"] == "transfer"
        assert len(peer.of_type("tool.call")) == 1


@pytest.mark.anyio
async def test_the_caller_hanging_up_ends_the_call_record(world: World) -> None:
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.end("vs_1", "caller_hung_up", 12000)
        await until(lambda: stored_call(world)[1] == "caller_hung_up")
    state, _reason, _outcome, _ = stored_call(world)
    assert state == "completed"
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_a_correction_clears_queued_speech_and_is_answered(world: World) -> None:
    world.llm.push(say("Which room is the sink in?"), say("Which room is the toilet in?"))
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.said("vs_1", "the sink please")
        await peer.expect("agent.say")
        await peer.said("vs_1", "the toilet please", correction=True)
        assert (await peer.expect("agent.say"))["text"] == "Which room is the toilet in?"
        assert peer.of_type("agent.clear")[0]["session_id"] == "vs_1"


@pytest.mark.anyio
async def test_frames_the_sdk_does_not_know_and_error_frames_do_not_stop_the_call(world: World) -> None:
    world.llm.push(say("Still here."))
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.send(type="future.frame", session_id="vs_1", detail="added in a later 1.x release")
        await peer.send(type="error", error={"code": "frame_not_allowed", "message": "Not allowed."}, session_id="vs_1")
        await peer.said("vs_1", "hello")
        assert (await peer.expect("agent.say"))["text"] == "Still here."


@pytest.mark.anyio
async def test_a_hidden_caller_is_told_the_tools_need_a_number(world: World) -> None:
    world.llm.push(say("I cannot see your number, so let me put you through."))
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session(caller=None)
        await peer.expect("agent.say")
        await peer.said("vs_1", "my sink is clogged")
        await peer.expect("agent.say")
    assert "number is hidden" in world.llm.requests[0].system
    found = world.state.call_log.detail("call_1")
    assert found is not None
    assert found[0].from_number is None


@pytest.mark.anyio
async def test_two_calls_on_one_connection_stay_separate(world: World) -> None:
    def reply(_system: str, messages: Sequence[Message]) -> Completion:
        last = messages[-1]
        if last.tool_results:
            return say("Logged.")
        if "ants" in last.text:
            return call("report_issue", {**ISSUE, "unit": "4B", "tenant_name": "Maria Lopez"})
        return call("report_issue", {**ISSUE, "unit": "7D", "tenant_name": "Liam Walker", "category": "Lockout"})

    world.llm.push(reply, reply, reply, reply)
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session("vs_1", "call_1", CALLER, token=TOKEN_1)
        await peer.start_session("vs_2", "call_2", OTHER, token=TOKEN_2)
        greetings = {(await peer.expect("agent.say"))["session_id"] for _ in range(2)}
        assert greetings == {"vs_1", "vs_2"}
        await peer.said("vs_1", "I have ants")
        await peer.said("vs_2", "I am locked out")
        done: set[str] = set()
        while len(done) < 2:
            frame = await peer.expect("agent.say")
            if frame["text"] == "Logged.":
                done.add(frame["session_id"])
        assert done == {"vs_1", "vs_2"}
    [first] = world.state.work_orders.find_open(CALLER)
    [second] = world.state.work_orders.find_open(OTHER)
    assert (first.tenant_name, first.unit, first.call_id) == ("Maria Lopez", "4B", "call_1")
    assert (second.tenant_name, second.unit, second.call_id) == ("Liam Walker", "7D", "call_2")


@pytest.mark.anyio
async def test_a_call_over_the_concurrency_limit_is_turned_away_politely(make_world: Callable[..., World]) -> None:
    world = make_world(max_concurrent_calls=1)
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session("vs_1", "call_1", CALLER, token=TOKEN_1)
        assert (await peer.expect("agent.say"))["session_id"] == "vs_1"
        await peer.start_session("vs_2", "call_2", OTHER, token=TOKEN_2)
        busy = await peer.expect("agent.say")
        assert busy["session_id"] == "vs_2"
        assert "very busy" in busy["text"]
        transfer = await peer.expect("tool.call")
        assert (transfer["session_id"], transfer["name"]) == ("vs_2", "transfer")
        await peer.answer_tool(transfer)
        await peer.end("vs_2", "transferred")
        await until(lambda: stored_call(world, "call_2")[1] == "transferred")
        assert world.state.manager.active == 1


@pytest.mark.anyio
async def test_a_lost_connection_is_resumed_by_the_sdk_and_the_call_goes_on(world: World) -> None:
    world.llm.push(say("Welcome back to the line."))
    async with voice_server() as server, serving(agent_for(world, server)):
        first = await server.accept()
        await first.ready()
        await first.start_session(token=TOKEN_1)
        await first.expect("agent.say")
        await first.connection.close(1011)
        second = await server.accept()
        await second.ready()
        resume = await second.expect("session.resume")
        assert resume["session_id"] == "vs_1"
        assert resume["token"] == TOKEN_1
        assert resume["received"] == 0
        await second.send(
            type="session.resumed", session_id="vs_1", received=1, resume={"token": TOKEN_2, "window_ms": 15000}
        )
        await second.said("vs_1", "are you there?")
        assert (await second.expect("agent.say"))["text"] == "Welcome back to the line."
    assert stored_call(world)[3][-1] == ("agent", "Welcome back to the line.")


@pytest.mark.anyio
async def test_a_session_that_cannot_be_resumed_is_marked_lost(world: World) -> None:
    async with voice_server() as server, serving(agent_for(world, server)):
        first = await server.accept()
        await first.ready()
        await first.start_session()
        await first.expect("agent.say")
        await first.connection.close(1011)
        second = await server.accept()
        await second.ready()
        await second.expect("session.resume")
        await second.send(
            type="error",
            error={"code": "resume_failed", "message": "The session can no longer be resumed."},
            session_id="vs_1",
            frame_type="session.resume",
        )
        await until(lambda: stored_call(world)[1] == "session_lost")
    assert stored_call(world)[0] == "failed"
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_a_draining_connection_moves_its_sessions_to_a_new_one(world: World) -> None:
    world.llm.push(say("Still on the line."))
    async with voice_server() as server, serving(agent_for(world, server)):
        first = await server.accept()
        await first.ready()
        await first.start_session()
        await first.expect("agent.say")
        await first.send(type="connection.draining")
        second = await server.accept()
        await second.ready()
        resume = await second.expect("session.resume")
        assert resume["token"] == TOKEN_1
        await second.send(
            type="session.resumed", session_id="vs_1", received=1, resume={"token": TOKEN_2, "window_ms": 15000}
        )
        await second.said("vs_1", "hello")
        assert (await second.expect("agent.say"))["text"] == "Still on the line."


@pytest.mark.anyio
async def test_sent_refusing_the_connection_is_reported_with_the_reason(world: World) -> None:
    async with voice_server() as server:
        server.refuse = HTTPStatus.FORBIDDEN
        with pytest.raises(Refused) as refusal:
            await asyncio.wait_for(agent_for(world, server).run(), 5)
    assert refusal.value.status == 403
    assert "voice is not enabled for the account" in refusal.value.reason


@pytest.mark.anyio
async def test_the_agent_never_puts_the_api_key_in_a_frame_or_a_url(world: World) -> None:
    world.llm.push(say("Hello."))
    async with voice_server() as server, serving(agent_for(world, server)):
        peer = await server.accept()
        await peer.ready()
        await peer.start_session()
        await peer.expect("agent.say")
        await peer.said("vs_1", "hello")
        await peer.expect("agent.say")
        assert KEY not in peer.path
        assert KEY not in str(peer.seen)


@pytest.mark.anyio
async def test_stopping_the_agent_closes_the_connection_with_code_1000(world: World) -> None:
    async with voice_server() as server:
        agent = agent_for(world, server)
        async with serving(agent):
            peer = await server.accept()
            await peer.ready()
            await peer.start_session()
            await peer.expect("agent.say")
        await asyncio.wait_for(peer.connection.wait_closed(), 5)
        assert peer.connection.close_code == 1000
