"""Plays Sent when Sent dials the app: a signed handshake, then the frames of one call, over a real WebSocket."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import itertools
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI
from websockets.asyncio.client import ClientConnection, connect

SUBPROTOCOL = "sent.voice.v1"
TIMEOUT = 5.0
SIGNING_KEY = b"serve-mode-test-key-0123456789ab"
SIGNING_SECRET = "whsec_" + base64.b64encode(SIGNING_KEY).decode()
AGENT_ID = "agent_9f2ab000-0000-4000-8000-000000000001"
# Two handshakes in one second share a signature. Each default handshake gets a timestamp of its own, so a test that
# counts replays is not mixed up with the burst that the guard allows for calls that start together.
_offsets = itertools.count()


def sign(agent_id: str, timestamp: str, key: bytes = SIGNING_KEY) -> str:
    digest = hmac.new(key, f"{agent_id}.{timestamp}.".encode(), hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def handshake_headers(
    *,
    agent_id: str = AGENT_ID,
    event_id: str = "vs_1",
    timestamp: int | None = None,
    key: bytes = SIGNING_KEY,
    signature: str | None = None,
) -> dict[str, str]:
    stamp = str(int(time.time()) + next(_offsets) % 250 if timestamp is None else timestamp)
    return {
        "X-Webhook-ID": agent_id,
        "X-Webhook-Event-ID": event_id,
        "X-Webhook-Timestamp": stamp,
        "X-Webhook-Signature": signature or sign(agent_id, stamp, key),
    }


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[int]:
    """Runs the app on a free port with uvicorn, so the upgrade, the refusals and the closes are the real ones."""
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", lifespan="on", timeout_graceful_shutdown=2
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        while not server.started:
            if task.done() or asyncio.get_running_loop().time() > deadline:
                raise RuntimeError("The test server did not start.")
            await asyncio.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


class Sent:
    """One connection that Sent opened, seen from Sent's side."""

    def __init__(self, socket: ClientConnection) -> None:
        self.socket = socket
        self.seen: list[dict[str, Any]] = []

    @property
    def subprotocol(self) -> str | None:
        return self.socket.subprotocol

    async def send(self, **frame: Any) -> None:
        await self.socket.send(json.dumps(frame))

    async def next(self, timeout: float = TIMEOUT) -> dict[str, Any]:
        raw = await asyncio.wait_for(self.socket.recv(), timeout)
        frame: dict[str, Any] = json.loads(raw)
        self.seen.append(frame)
        return frame

    async def expect(self, kind: str, timeout: float = TIMEOUT) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            frame = await self.next(max(0.01, deadline - asyncio.get_running_loop().time()))
            if frame.get("type") == kind:
                return frame

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [frame for frame in self.seen if frame.get("type") == kind]

    async def ready(self) -> None:
        await self.send(type="connection.ready", protocol_version="1.0.0", heartbeat_interval_ms=5000, max_sessions=1)

    async def start_session(
        self,
        session_id: str = "vs_1",
        call_id: str = "call_1",
        caller: str | None = "+14155550100",
        to: str = "+14155550123",
        agent_id: str = AGENT_ID,
        session_type: str = "text",
        started_at: str = "2026-12-02T15:00:00Z",
    ) -> None:
        frame: dict[str, Any] = {
            "type": "session.start",
            "session_id": session_id,
            "call_id": call_id,
            "agent_id": agent_id,
            "direction": "inbound",
            "from": {"kind": "number", "value": caller} if caller else {"kind": "anonymous"},
            "to": {"kind": "number", "value": to},
            "session_type": session_type,
            "language": "en-US",
            "max_duration_ms": 270000,
            "started_at": started_at,
        }
        if session_type == "audio":
            frame["audio"] = {"stream": 1, "sample_rate": 16000}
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

    async def closed_with(self, timeout: float = TIMEOUT) -> int:
        """Waits for the server to close the connection and returns the close code."""
        await asyncio.wait_for(self.socket.wait_closed(), timeout)
        assert self.socket.close_code is not None
        return self.socket.close_code


@asynccontextmanager
async def dial(port: int, headers: dict[str, str] | None = None, *, offer: bool = True) -> AsyncIterator[Sent]:
    """Opens the connection the way Sent does: the sent.voice.v1 subprotocol and the signed headers."""
    async with connect(
        f"ws://127.0.0.1:{port}/voice/ws",
        subprotocols=[SUBPROTOCOL] if offer else None,  # type: ignore[list-item]
        additional_headers=headers if headers is not None else handshake_headers(),
        open_timeout=TIMEOUT,
        close_timeout=1.0,
    ) as socket:
        yield Sent(socket)
