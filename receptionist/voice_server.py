"""`/voice/ws`: the route that Sent dials for each call when the agent has a `websocket_url`.

Sent opens one WebSocket per call, signs the handshake, and sends `connection.ready`, `session.start`, the caller's
words and `session.end`. The frames are the ones the SDK speaks when this app connects out, so the session, the
speech port, the call manager and everything below them are the same code in both ways of connecting.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, cast

from fastapi import APIRouter, WebSocket
from fastapi.responses import JSONResponse
from sentdm_voice_agents import Session, frames
from starlette.websockets import WebSocketDisconnect

from .handshake import SUBPROTOCOL, VOICE_PATH, Refusal, verify_handshake
from .state import AppState
from .voice import SentSessionPort, session_info

log = logging.getLogger("receptionist")

router = APIRouter()

DEFAULT_HEARTBEAT_SECONDS = 5.0
SILENT_INTERVALS = 3
START_SECONDS = 10.0
SETTLE_SECONDS = 15.0
CLOSE_POLICY = 1008
CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001


@dataclass(frozen=True)
class Lost:
    """Put on the session's queue when the connection went away before `session.end`."""

    reason: str


Item = frames.UserSaid | frames.SessionEnd | Lost


class ServerConnection:
    """The few things a `Session` asks of the connection it is on, backed by the WebSocket that Sent opened."""

    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self._lock = asyncio.Lock()

    async def send(self, frame: frames.Frame) -> None:
        data = frames.encode(frame)
        try:
            async with self._lock:
                await self.websocket.send_text(json.dumps(data))
        except (WebSocketDisconnect, RuntimeError, OSError):
            log.info("not sent: %s, the connection is not open", data["type"])

    async def send_bytes(self, frame: bytes) -> None:
        return None


async def refuse(websocket: WebSocket, refusal: Refusal) -> None:
    """Turns the handshake away before the upgrade, with the status Sent documents. A server that cannot send a
    denial response closes the socket instead, which the client sees as a 403."""
    log.warning("Refused a voice handshake: %s.", refusal.code)
    body = JSONResponse({"error": refusal.message, "code": refusal.code}, status_code=refusal.status)
    try:
        await websocket.send_denial_response(body)
    except RuntimeError:
        await websocket.close(code=CLOSE_POLICY, reason=refusal.code)


class VoiceConnection:
    """One call on one WebSocket: reads Sent's frames and runs the session they describe."""

    def __init__(self, state: AppState, websocket: WebSocket) -> None:
        self.state = state
        self.websocket = websocket
        self.connection = ServerConnection(websocket)
        self.session: Session | None = None
        self.heartbeat = DEFAULT_HEARTBEAT_SECONDS
        self._inbox: asyncio.Queue[Item] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._ended = False
        self._closing: tuple[int, str] | None = None

    async def run(self) -> None:
        reason = "session_lost"
        try:
            await self._read()
        except asyncio.CancelledError:
            reason = "shutdown"
            raise
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("The voice connection failed.")
        finally:
            await self._settle(reason)
        await self._close()

    async def _read(self) -> None:
        opened = time.monotonic()
        while not self._closing and not self._ended:
            wait = SILENT_INTERVALS * self.heartbeat
            if self.session is None:
                wait = min(wait, max(0.1, START_SECONDS - (time.monotonic() - opened)))
            try:
                message = await asyncio.wait_for(self.websocket.receive(), wait)
            except TimeoutError:
                log.warning("No frame from Sent for %.0f seconds, so the connection is treated as lost.", wait)
                return
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            if text is None:
                continue
            await self._handle(text)

    async def _handle(self, raw: str) -> None:
        try:
            frame = frames.decode(json.loads(raw))
        except ValueError as error:
            log.warning("Ignored a frame from Sent: %s", error)
            return
        if isinstance(frame, frames.ConnectionReady):
            self.heartbeat = max(1.0, frame.heartbeat_interval_ms / 1000)
            log.info("Sent is ready: protocol %s, room for %s call.", frame.protocol_version, frame.max_sessions)
        elif isinstance(frame, frames.Ping):
            await self.connection.send(frames.Pong(ts=frame.ts))
        elif isinstance(frame, frames.SessionStart):
            await self._start(frame)
        elif isinstance(frame, frames.ErrorFrame):
            log.warning("Sent refused a frame (%s): %s", frame.error.code, frame.error.message)
        elif isinstance(frame, frames.UserSaid | frames.ToolResult | frames.SessionEnd):
            self._session_frame(frame)
        else:
            log.info("Ignored a %s frame.", frame.TYPE)

    async def _start(self, start: frames.SessionStart) -> None:
        if self.session is not None:
            log.warning("Ignored a second session.start on a connection that carries one call.")
            return
        if start.agent_id != self.state.settings.sent_voice_agent_id:
            self._close_with(CLOSE_POLICY, "wrong agent")
            return
        if start.session_type != "text":
            log.warning("Refused session %s: this app answers text sessions only.", start.session_id)
            self._close_with(CLOSE_POLICY, "text sessions only")
            return
        try:
            known = await asyncio.to_thread(self.state.call_log.session_known, start.session_id)
        except Exception:
            log.warning("Could not check session %s against the call log.", start.session_id, exc_info=True)
            known = False
        if known:
            log.warning("Refused session %s: a call already ran under this id.", start.session_id)
            self._close_with(CLOSE_POLICY, "duplicate session")
            return
        # The SDK's Session only calls send and send_bytes on its connection, so this stands in for its own.
        session = Session(start, cast("Any", self.connection))
        self.session = session
        self._task = asyncio.create_task(self._run_session(session))

    def _session_frame(self, frame: frames.UserSaid | frames.ToolResult | frames.SessionEnd) -> None:
        session = self.session
        if session is None or frame.session_id != session.id or self._ended:
            return
        session._read(frame)
        if isinstance(frame, frames.ToolResult):
            session._answer_tool(frame)
            return
        self._inbox.put_nowait(frame)
        if isinstance(frame, frames.SessionEnd):
            session._finish(frame)
            self._ended = True

    async def _run_session(self, session: Session) -> None:
        """The session's own task, as the SDK runs one: the call manager never blocks the reader, which has to
        deliver the `tool.result` that a transfer or a hangup waits for."""
        manager = self.state.manager
        await self._safely(manager.start(SentSessionPort(session), session_info(session)))
        while True:
            item = await self._inbox.get()
            if isinstance(item, frames.UserSaid):
                await self._safely(manager.hear(session.id, item.text, item.correction))
            elif isinstance(item, frames.SessionEnd):
                await self._safely(manager.end(session.id, item.reason, item.duration_ms))
                return
            else:
                await self._safely(manager.lost(session.id, item.reason))
                return

    @staticmethod
    async def _safely(work: Any) -> None:
        try:
            await work
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("A call handler failed.")

    def _close_with(self, code: int, reason: str) -> None:
        self._closing = (code, reason)

    async def _settle(self, reason: str) -> None:
        """Before the handler returns, the call is recorded as ended, so a function that is frozen afterwards
        leaves no call open."""
        session, task = self.session, self._task
        if session is None or task is None:
            return
        if not self._ended:
            session._abandon()
            self._inbox.put_nowait(Lost(reason))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), SETTLE_SECONDS)

    async def _close(self) -> None:
        code, reason = self._closing or (CLOSE_NORMAL, "")
        with contextlib.suppress(Exception):
            await self.websocket.close(code=code, reason=reason)


@router.websocket(VOICE_PATH)
async def voice_socket(websocket: WebSocket) -> None:
    state: AppState = websocket.app.state.services
    settings = state.settings
    if settings.serve_problems():
        log.error("Refused a voice handshake: %s", " ".join(settings.serve_problems()))
        await refuse(websocket, Refusal(503, "not_configured", "This app is not set up to take calls from Sent yet."))
        return
    headers = {name.lower(): value for name, value in websocket.headers.items()}
    refusal = verify_handshake(
        headers,
        secret=settings.sent_voice_signing_secret,
        agent_id=settings.sent_voice_agent_id,
        guard=state.handshakes,
    )
    if refusal is not None:
        await refuse(websocket, refusal)
        return
    offered = websocket.scope.get("subprotocols", [])
    await websocket.accept(subprotocol=SUBPROTOCOL if SUBPROTOCOL in offered else None)
    await VoiceConnection(state, websocket).run()
