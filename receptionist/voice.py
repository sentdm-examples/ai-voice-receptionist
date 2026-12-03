"""The adapter between the Sent Voice Agents SDK and the call manager."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sentdm_voice_agents import DEFAULT_URL, Agent, Session, SessionEnded, frames

from .calls import CallManager, SessionInfo
from .config import Settings
from .conversation import CallEnded, SpeechPort

log = logging.getLogger("receptionist")


@dataclass
class AgentStatus:
    """What the admin page shows about the connection to Sent."""

    state: str = "not_running"
    detail: str = "The voice agent has not been started."
    since: datetime = field(default_factory=lambda: datetime.now(UTC))

    def set(self, state: str, detail: str) -> None:
        self.state = state
        self.detail = detail
        self.since = datetime.now(UTC)


SERVING_DETAIL = "Sent dials this app. It opens one WebSocket to /voice/ws for each call and holds none in between."


def serve_status(settings: Settings) -> AgentStatus:
    """The status of an app that Sent dials: ready when it is set up, and not running when it is not."""
    problems = settings.serve_problems()
    if problems:
        return AgentStatus("not_running", f"Calls from Sent are refused. {' '.join(problems)}")
    return AgentStatus("serving", SERVING_DETAIL)


class SentSessionPort(SpeechPort):
    def __init__(self, session: Session) -> None:
        self.session = session

    async def say(self, text: str) -> None:
        try:
            await self.session.say(text)
        except SessionEnded:
            raise CallEnded from None

    async def clear(self) -> None:
        try:
            await self.session.clear()
        except SessionEnded:
            raise CallEnded from None

    async def transfer(self, number: str) -> bool:
        try:
            result = await self.session.transfer(number)
        except SessionEnded:
            raise CallEnded from None
        if not result.ok:
            code = result.error.code if result.error else "unknown"
            log.warning("Sent did not transfer call %s: %s", self.session.call_id, code)
        return result.ok

    async def hangup(self) -> None:
        try:
            await self.session.hangup()
        except SessionEnded:
            raise CallEnded from None


def _number(party: frames.Party | None) -> str | None:
    return party.value if party is not None and party.kind == "number" else None


def _started_at(session: Session) -> datetime:
    try:
        parsed = datetime.fromisoformat(session.started_at.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def session_info(session: Session) -> SessionInfo:
    """What the call log needs to know about a session, the same in both ways of connecting."""
    return SessionInfo(
        call_id=session.call_id,
        session_id=session.id,
        from_number=_number(session.from_),
        to_number=_number(session.to),
        started_at=_started_at(session),
    )


class ReceptionistAgent(Agent):
    def __init__(
        self, *, api_key: str, agent_id: str, manager: CallManager, status: AgentStatus, url: str = ""
    ) -> None:
        super().__init__(api_key=api_key, agent_id=agent_id, url=url or DEFAULT_URL)
        self.manager = manager
        self.status = status

    async def on_connected(self, ready: frames.ConnectionReady) -> None:
        self.status.set(
            "connected", f"Connected to Sent. Protocol {ready.protocol_version}, up to {ready.max_sessions} calls."
        )

    async def on_session_start(self, session: Session) -> None:
        await self.manager.start(SentSessionPort(session), session_info(session))

    async def on_user_said(self, session: Session, said: frames.UserSaid) -> None:
        await self.manager.hear(session.id, said.text, said.correction)

    async def on_session_end(self, session: Session, end: frames.SessionEnd) -> None:
        await self.manager.end(session.id, end.reason, end.duration_ms)

    async def on_session_lost(self, session: Session) -> None:
        await self.manager.lost(session.id)

    async def on_error(self, error: frames.ErrorFrame) -> None:
        log.warning("Sent refused a frame (%s): %s", error.error.code, error.error.message)
