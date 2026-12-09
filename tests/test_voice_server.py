"""The /voice/ws route: Sent dials the app, one WebSocket per call, over a real uvicorn server."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from websockets.exceptions import InvalidStatus

from receptionist import voice_server
from receptionist.main import create_app
from receptionist.voice import AgentStatus

from .conftest import AGENT_ID, CALLER, FRONT_DESK, World, call, say
from .dialer import SIGNING_SECRET, dial, handshake_headers, running

SERVE = {"voice_mode": "serve", "sent_voice_signing_secret": SIGNING_SECRET}

MakeWorld = Callable[..., World]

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


@asynccontextmanager
async def serving(world: World) -> AsyncIterator[tuple[FastAPI, int]]:
    app = create_app(world.settings, state=world.state)
    async with running(app) as port:
        yield app, port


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


async def refused_with(port: int, headers: dict[str, str]) -> int:
    with pytest.raises(InvalidStatus) as refusal:
        async with dial(port, headers):
            pass
    return refusal.value.response.status_code


@pytest.mark.anyio
async def test_a_signed_handshake_is_accepted_with_the_subprotocol(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        assert sent.subprotocol == "sent.voice.v1"
        await sent.ready()
        await sent.send(type="ping", ts=1792411215000)
        assert (await sent.expect("pong"))["ts"] == 1792411215000


@pytest.mark.anyio
async def test_a_handshake_without_the_subprotocol_is_still_served(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port, offer=False) as sent:
        assert sent.subprotocol is None
        await sent.send(type="ping", ts=5)
        assert (await sent.expect("pong"))["ts"] == 5


@pytest.mark.anyio
async def test_every_ping_gets_a_pong_with_the_same_timestamp(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        for ts in (1792411215000, 1792411220000, 1792411225000):
            await sent.send(type="ping", ts=ts)
            assert (await sent.expect("pong"))["ts"] == ts


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "make_headers"),
    [
        ("bad signature", lambda: handshake_headers(signature="v1," + "AAAA" * 11)),
        ("wrong key", lambda: handshake_headers(key=b"another-signing-key-0123456789ab")),
        ("stale", lambda: handshake_headers(timestamp=int(time.time()) - 400)),
        ("future", lambda: handshake_headers(timestamp=int(time.time()) + 400)),
        ("another agent", lambda: handshake_headers(agent_id="agent_00000000-0000-4000-8000-000000000002")),
        ("no signature", lambda: {k: v for k, v in handshake_headers().items() if k != "X-Webhook-Signature"}),
        ("no headers", dict),
    ],
)
async def test_a_handshake_that_fails_verification_gets_401_before_the_upgrade(
    make_world: MakeWorld, label: str, make_headers: Callable[[], dict[str, str]]
) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port):
        assert await refused_with(port, make_headers()) == 401, label
    assert world.state.call_log.list_calls() == []


@pytest.mark.anyio
async def test_a_replayed_handshake_is_refused_even_under_another_event_id(make_world: MakeWorld) -> None:
    world = make_world(**SERVE, max_concurrent_calls=1)
    async with serving(world) as (_app, port):
        headers = handshake_headers(event_id="vs_replay")
        async with dial(port, headers) as sent:
            await sent.send(type="ping", ts=1)
            await sent.expect("pong")
        assert await refused_with(port, headers) == 401
        assert await refused_with(port, {**headers, "X-Webhook-Event-ID": "vs_changed"}) == 401
        assert await refused_with(port, {k: v for k, v in headers.items() if k != "X-Webhook-Event-ID"}) == 401
        async with dial(port, handshake_headers()) as sent:
            await sent.send(type="ping", ts=2)
            await sent.expect("pong")


@pytest.mark.anyio
async def test_two_calls_that_start_in_the_same_second_both_connect(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port):
        headers = handshake_headers()
        async with dial(port, headers) as first, dial(port, headers) as second:
            await first.send(type="ping", ts=1)
            await first.expect("pong")
            await second.send(type="ping", ts=2)
            await second.expect("pong")


@pytest.mark.anyio
async def test_an_app_without_the_signing_secret_refuses_every_call_with_503(make_world: MakeWorld) -> None:
    world = make_world(voice_mode="serve")
    async with serving(world) as (_app, port):
        assert await refused_with(port, handshake_headers()) == 503


@pytest.mark.anyio
async def test_the_route_does_not_exist_in_connect_mode(make_world: MakeWorld) -> None:
    world = make_world()
    async with serving(world) as (_app, port):
        with pytest.raises(InvalidStatus) as refusal:
            async with dial(port):
                pass
        assert refusal.value.response.status_code in (403, 404)


@pytest.mark.anyio
async def test_a_full_call_logs_a_ticket_texts_and_is_stored_like_a_call_in_connect_mode(
    make_world: MakeWorld,
) -> None:
    world = make_world(**SERVE)
    world.llm.push(
        say("Is there a gas smell, an alarm, water near outlets, or any fire or smoke?"),
        call("report_issue", ISSUE, text="One moment."),
        say("Your ticket is logged, Maria. A text is on its way."),
        call("end_call", text="Thank you for calling. Goodbye."),
    )
    async with serving(world) as (app, port), dial(port, handshake_headers(event_id="vs_1")) as sent:
        await sent.ready()
        await sent.start_session()
        greeting = await sent.expect("agent.say")
        assert greeting["session_id"] == "vs_1"
        assert greeting["text"].startswith("Thank you for calling Cedar Court Apartments.")
        assert app.state.services.status.state == "serving"
        assert world.state.active_calls() == 1

        await sent.said("vs_1", "There are ants in the kitchen of 4B")
        assert "gas smell" in (await sent.expect("agent.say"))["text"]
        await sent.said("vs_1", "no to all of that, my name is Maria Lopez")
        assert (await sent.expect("agent.say"))["text"] == "One moment."
        assert "A text is on its way" in (await sent.expect("agent.say"))["text"]
        await sent.said("vs_1", "no, that is all")
        assert (await sent.expect("agent.say"))["text"] == "Thank you for calling. Goodbye."
        hangup = await sent.expect("tool.call")
        assert (hangup["name"], hangup.get("arguments") or {}) == ("hangup", {})
        await sent.answer_tool(hangup)
        await sent.end("vs_1", "agent_hung_up", 41000)
        assert await sent.closed_with() == 1000
        await until(lambda: stored_call(world)[1] == "agent_hung_up")

    state, reason, outcome, transcript = stored_call(world)
    assert (state, reason, outcome) == ("completed", "agent_hung_up", "reported")
    assert transcript[0] == ("agent", greeting["text"])
    assert ("caller", "There are ants in the kitchen of 4B") in transcript
    assert ("agent", "Your ticket is logged, Maria. A text is on its way.") in transcript
    assert len(world.sms.requests) == 1
    assert world.sms.requests[0].to == CALLER
    orders = world.state.work_orders.find_open(CALLER)
    assert len(orders) == 1
    assert (orders[0].call_id, orders[0].sms_status) == ("call_1", "queued")
    assert world.state.active_calls() == 0
    assert world.state.manager.active == 0


@pytest.mark.anyio
async def test_a_transfer_waits_for_its_tool_result_while_the_connection_keeps_reading(make_world: MakeWorld) -> None:
    world = make_world(call("transfer_to_front_desk", text="Of course. One moment."), **SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.start_session()
        await sent.expect("agent.say")
        await sent.said("vs_1", "I want to talk to a person")
        assert (await sent.expect("agent.say"))["text"] == "Of course. One moment."
        transfer = await sent.expect("tool.call")
        assert transfer["name"] == "transfer"
        assert transfer["arguments"] == {"to": {"kind": "number", "value": FRONT_DESK}}
        await sent.send(type="ping", ts=9)
        assert (await sent.expect("pong"))["ts"] == 9
        await sent.answer_tool(transfer)
        await sent.end("vs_1", "transferred")
        assert await sent.closed_with() == 1000
        await until(lambda: stored_call(world)[1] == "transferred")
    assert stored_call(world)[:3] == ("completed", "transferred", "transferred")


@pytest.mark.anyio
async def test_a_busy_line_is_turned_away_without_blocking_the_reader(make_world: MakeWorld) -> None:
    world = make_world(max_concurrent_calls=1, **SERVE)
    async with serving(world) as (_app, port), dial(port, handshake_headers(event_id="vs_1")) as first:
        await first.ready()
        await first.start_session("vs_1", "call_1")
        await first.expect("agent.say")
        async with dial(port, handshake_headers(event_id="vs_2")) as second:
            await second.ready()
            await second.start_session("vs_2", "call_2")
            busy = await second.expect("agent.say")
            assert "very busy" in busy["text"]
            transfer = await second.expect("tool.call")
            assert transfer["name"] == "transfer"
            await second.answer_tool(transfer)
            await second.end("vs_2", "transferred")
            assert await second.closed_with() == 1000
        await first.end("vs_1", "caller_hung_up")
        assert await first.closed_with() == 1000
    assert stored_call(world, "call_2")[1] == "transferred"
    assert stored_call(world, "call_1")[1] == "caller_hung_up"


@pytest.mark.anyio
async def test_a_call_that_reaches_the_duration_limit_is_completed_with_that_reason(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.start_session()
        await sent.expect("agent.say")
        await sent.end("vs_1", "max_duration", 270000)
        assert await sent.closed_with() == 1000
        await until(lambda: stored_call(world)[1] == "max_duration")
    assert stored_call(world)[0] == "completed"


@pytest.mark.anyio
async def test_a_connection_that_drops_mid_call_is_recorded_as_lost(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port):
        async with dial(port) as sent:
            await sent.ready()
            await sent.start_session()
            await sent.expect("agent.say")
            sent.socket.transport.abort()
        await until(lambda: stored_call(world)[1] == "session_lost")
        await until(lambda: world.state.manager.active == 0)
    assert stored_call(world)[0] == "failed"
    assert world.state.active_calls() == 0


@pytest.mark.anyio
async def test_a_close_without_session_end_is_recorded_as_lost(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port):
        async with dial(port) as sent:
            await sent.ready()
            await sent.start_session()
            await sent.expect("agent.say")
            await sent.socket.close(1001)
        await until(lambda: stored_call(world)[1] == "session_lost")


@pytest.mark.anyio
async def test_a_replayed_session_id_is_refused_by_the_call_log(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port):
        async with dial(port, handshake_headers(event_id="vs_1")) as sent:
            await sent.ready()
            await sent.start_session("vs_1", "call_1")
            await sent.expect("agent.say")
            await sent.end("vs_1", "caller_hung_up")
            await sent.closed_with()
        await until(lambda: stored_call(world)[1] == "caller_hung_up")
        async with dial(port, handshake_headers(event_id="vs_again")) as again:
            await again.ready()
            await again.start_session("vs_1", "call_9")
            assert await again.closed_with() == 1008
    assert world.state.call_log.detail("call_9") is None
    assert len(world.state.call_log.list_calls()) == 1


@pytest.mark.anyio
async def test_a_session_for_another_agent_is_refused(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.start_session(agent_id="agent_00000000-0000-4000-8000-000000000002")
        assert await sent.closed_with() == 1008
    assert world.state.call_log.list_calls() == []


@pytest.mark.anyio
async def test_an_audio_session_is_refused_because_the_agent_is_a_text_agent(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.start_session(session_type="audio")
        assert await sent.closed_with() == 1008
    assert world.state.call_log.list_calls() == []


@pytest.mark.anyio
async def test_a_connection_that_never_starts_a_session_is_closed(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voice_server, "START_SECONDS", 0.3)
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        assert await sent.closed_with() == 1000


@pytest.mark.anyio
async def test_a_second_session_on_the_connection_is_ignored(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.start_session("vs_1", "call_1")
        await sent.expect("agent.say")
        await sent.start_session("vs_2", "call_2")
        await sent.send(type="ping", ts=3)
        await sent.expect("pong")
        await sent.end("vs_1", "caller_hung_up")
        await sent.closed_with()
    assert world.state.call_log.detail("call_2") is None


@pytest.mark.anyio
async def test_frames_that_are_not_valid_are_ignored_and_audio_is_dropped(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    async with serving(world) as (_app, port), dial(port) as sent:
        await sent.ready()
        await sent.socket.send("not json")
        await sent.socket.send(json.dumps({"type": "user.said"}))
        await sent.socket.send(json.dumps({"type": "something.new", "session_id": "vs_1"}))
        await sent.socket.send(b"\x00\x01" + b"\x00" * 640)
        await sent.send(type="ping", ts=4)
        assert (await sent.expect("pong"))["ts"] == 4


@pytest.mark.anyio
async def test_the_summary_counts_active_calls_from_the_database(make_world: MakeWorld) -> None:
    world = make_world(say("ok"), **SERVE)
    async with (
        serving(world) as (_app, port),
        dial(port) as sent,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as web,
    ):
        assert (await web.post("/api/admin/login", json={"password": world.settings.admin_password})).status_code == 200
        await sent.ready()
        await sent.start_session()
        await sent.expect("agent.say")
        assert (await web.get("/api/admin/summary")).json()["activeCalls"] == 1
        readiness = (await web.get("/api/admin/readiness")).json()
        assert readiness["activeCalls"] == 1
        assert readiness["agent"]["state"] == "serving"
        await sent.end("vs_1", "caller_hung_up")
        await sent.closed_with()
        await until(lambda: world.state.active_calls() == 0)
        assert (await web.get("/api/admin/summary")).json()["activeCalls"] == 0


class StubSocket:
    """A WebSocket the test drives by hand, to cut a call off the way a stopped function does."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed: tuple[int, str] | None = None

    async def receive(self) -> dict[str, Any]:
        return await self.incoming.get()

    async def send_text(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)

    def deliver(self, **frame: Any) -> None:
        self.incoming.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})


@pytest.mark.anyio
async def test_a_cancelled_handler_records_the_call_as_ended_by_a_shutdown(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    stub = StubSocket()
    connection = voice_server.VoiceConnection(world.state, stub)  # type: ignore[arg-type]
    task = asyncio.create_task(connection.run())
    stub.deliver(type="connection.ready", protocol_version="1.0.0", heartbeat_interval_ms=5000, max_sessions=1)
    stub.deliver(
        type="session.start",
        session_id="vs_1",
        call_id="call_1",
        agent_id=AGENT_ID,
        direction="inbound",
        **{"from": {"kind": "number", "value": CALLER}},
        to={"kind": "number", "value": "+14155550123"},
        session_type="text",
        started_at="2026-12-02T15:00:00Z",
    )
    await until(lambda: any(frame["type"] == "agent.say" for frame in stub.sent))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stored_call(world)[1] == "shutdown"
    assert world.state.manager.active == 0


def test_the_status_of_a_set_up_app_says_that_sent_dials_it(make_world: MakeWorld) -> None:
    world = make_world(**SERVE)
    status: AgentStatus = world.state.status
    assert status.state == "serving"
    assert "Sent dials this app" in status.detail


def test_the_status_of_an_app_without_its_secret_says_calls_are_refused(make_world: MakeWorld) -> None:
    world = make_world(voice_mode="serve")
    assert world.state.status.state == "not_running"
    assert "SENT_VOICE_SIGNING_SECRET" in world.state.status.detail
