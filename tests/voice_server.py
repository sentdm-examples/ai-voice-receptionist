"""A local WebSocket server that speaks the sent.voice.v1 protocol the way Sent does, from the frames in the docs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

SUBPROTOCOL = "sent.voice.v1"
TIMEOUT = 5.0
RESUME_TOKEN = "vsr_example_token_000000000000000001"


class Peer:
    """One accepted connection, seen from Sent's side."""

    def __init__(self, connection: ServerConnection) -> None:
        self.connection = connection
        self.seen: list[dict[str, Any]] = []
        self.released = asyncio.Event()

    @property
    def authorization(self) -> str:
        return self.connection.request.headers.get("Authorization", "") if self.connection.request else ""

    @property
    def path(self) -> str:
        return self.connection.request.path if self.connection.request else ""

    @property
    def subprotocol(self) -> str | None:
        return self.connection.subprotocol

    async def send(self, **frame: Any) -> None:
        await self.connection.send(json.dumps(frame))

    async def next(self, timeout: float = TIMEOUT) -> dict[str, Any]:
        raw = await asyncio.wait_for(self.connection.recv(), timeout)
        frame: dict[str, Any] = json.loads(raw)
        self.seen.append(frame)
        return frame

    async def expect(self, kind: str, timeout: float = TIMEOUT) -> dict[str, Any]:
        """Reads frames until one of the wanted type arrives. Others stay in `seen`."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            frame = await self.next(max(0.01, deadline - asyncio.get_running_loop().time()))
            if frame.get("type") == kind:
                return frame

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [frame for frame in self.seen if frame.get("type") == kind]

    async def ready(self, max_sessions: int = 50, heartbeat_ms: int = 5000) -> None:
        await self.send(
            type="connection.ready",
            protocol_version="1.0.0",
            heartbeat_interval_ms=heartbeat_ms,
            max_sessions=max_sessions,
        )

    async def start_session(
        self,
        session_id: str = "vs_1",
        call_id: str = "call_1",
        caller: str | None = "+14155550100",
        to: str = "+14155550123",
        token: str | None = RESUME_TOKEN,
    ) -> None:
        frame: dict[str, Any] = {
            "type": "session.start",
            "session_id": session_id,
            "call_id": call_id,
            "agent_id": "agent_9f2ab000-0000-4000-8000-000000000001",
            "direction": "inbound",
            "from": {"kind": "number", "value": caller} if caller else {"kind": "anonymous"},
            "to": {"kind": "number", "value": to},
            "session_type": "text",
            "language": "en-US",
            "max_duration_ms": 600000,
            "started_at": "2026-12-02T15:00:00Z",
        }
        if token:
            frame["resume"] = {"token": token, "window_ms": 15000}
        await self.send(**frame)

    async def said(self, session_id: str, text: str, *, correction: bool = False) -> None:
        extra = {"correction": True} if correction else {}
        await self.send(type="user.said", session_id=session_id, text=text, **extra)

    async def answer_tool(
        self,
        call: dict[str, Any],
        ok: bool = True,
        code: str = "failed",
        message: str = "The transfer did not connect.",
    ) -> None:
        frame: dict[str, Any] = {
            "type": "tool.result",
            "session_id": call["session_id"],
            "call_ref": call["call_ref"],
            "ok": ok,
        }
        if not ok:
            frame["error"] = {"code": code, "message": message}
        await self.send(**frame)

    async def end(self, session_id: str, reason: str, duration_ms: int = 30000) -> None:
        await self.send(type="session.end", session_id=session_id, reason=reason, duration_ms=duration_ms)


class VoiceServer:
    def __init__(self) -> None:
        self.peers: asyncio.Queue[Peer] = asyncio.Queue()
        self.all: list[Peer] = []
        self.port = 0
        self.refuse: HTTPStatus | None = None
        self.handshakes: list[Request] = []

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/agents/connect"

    async def accept(self, timeout: float = TIMEOUT) -> Peer:
        return await asyncio.wait_for(self.peers.get(), timeout)

    async def _handler(self, connection: ServerConnection) -> None:
        peer = Peer(connection)
        self.all.append(peer)
        await self.peers.put(peer)
        try:
            await peer.released.wait()
        except asyncio.CancelledError:
            raise

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        self.handshakes.append(request)
        if self.refuse is not None:
            return Response(self.refuse.value, self.refuse.phrase, Headers(), b"")
        return None


@asynccontextmanager
async def voice_server() -> AsyncIterator[VoiceServer]:
    server = VoiceServer()
    async with serve(
        server._handler,
        "127.0.0.1",
        0,
        subprotocols=[SUBPROTOCOL],  # type: ignore[list-item]
        process_request=server._process_request,
    ) as running:
        server.port = running.sockets[0].getsockname()[1]
        try:
            yield server
        finally:
            for peer in server.all:
                peer.released.set()
