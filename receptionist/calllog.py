from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .clock import Clock
from .db import Database
from .messages import parse_time
from .models import Call, CallEvent, CallTurn

log = logging.getLogger("receptionist")

RANK = {"initiated": 1, "answered": 2, "in_progress": 3, "completed": 4, "failed": 4}
TERMINAL = frozenset({"completed", "failed"})
CALL_EVENTS = {
    "call.initiated": "initiated",
    "call.answered": "answered",
    "call.agent_connected": "in_progress",
    "call.completed": "completed",
    "call.failed": "failed",
}
GOOD_END_REASONS = frozenset({"caller_hung_up", "agent_hung_up", "transferred", "max_duration"})
MAX_TURN_CHARS = 4096


@dataclass(frozen=True)
class CallEventData:
    call_id: str
    event: str
    at: datetime
    number: str | None
    mode: str | None
    agent_id: str | None
    duration_seconds: int | None
    reason: str | None


def call_event_from_document(document: dict[str, object], fallback: datetime) -> CallEventData | None:
    event = str(document.get("event") or "")
    payload = document.get("payload")
    if event not in CALL_EVENTS or not isinstance(payload, dict):
        return None
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None

    def text(key: str) -> str | None:
        value = payload.get(key)
        return value if isinstance(value, str) and value else None

    duration = payload.get("duration_seconds")
    return CallEventData(
        call_id=call_id,
        event=event,
        at=parse_time(text("updated_at")) or parse_time(document.get("timestamp")) or fallback,
        number=text("number"),
        mode=text("mode"),
        agent_id=text("agent_id"),
        duration_seconds=duration if isinstance(duration, int) and not isinstance(duration, bool) else None,
        reason=text("reason"),
    )


def _ensure(session: Session, call_id: str, now: datetime) -> Call:
    call = session.get(Call, call_id)
    if call is not None:
        return call
    try:
        with session.begin_nested():
            call = Call(id=call_id, started_at=now, updated_at=now)
            session.add(call)
    except IntegrityError:
        found = session.get(Call, call_id)
        if found is None:
            raise
        return found
    return call


class CallLog:
    """Writes the call record, the transcript and the call events. Every method is a short synchronous write."""

    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock

    def session_started(
        self, call_id: str, session_id: str, from_number: str | None, to_number: str | None, started_at: datetime
    ) -> None:
        with self.db.session() as session:
            call = _ensure(session, call_id, started_at)
            call.session_id = session_id
            call.from_number = from_number
            call.to_number = to_number or call.to_number
            call.mode = "agent"
            call.started_at = min(call.started_at, started_at)
            if RANK.get(call.status, 0) < RANK["in_progress"]:
                call.status = "in_progress"
            call.updated_at = self.clock.now()
            session.add(CallEvent(call_id=call_id, event="session.start", at=self.clock.now()))
            session.commit()

    def add_turn(self, call_id: str, speaker: str, text: str) -> None:
        with self.db.session() as session:
            session.add(CallTurn(call_id=call_id, speaker=speaker, text=text[:MAX_TURN_CHARS], at=self.clock.now()))
            if speaker == "caller":
                session.execute(update(Call).where(Call.id == call_id).values(turns=Call.turns + 1))
            session.commit()

    def set_outcome(self, call_id: str, outcome: str) -> None:
        with self.db.session() as session:
            session.execute(update(Call).where(Call.id == call_id).values(outcome=outcome, updated_at=self.clock.now()))
            session.commit()

    def session_ended(self, call_id: str, reason: str, duration_ms: int | None = None) -> None:
        now = self.clock.now()
        with self.db.session() as session:
            call = _ensure(session, call_id, now)
            call.end_reason = reason
            call.ended_at = call.ended_at or now
            if duration_ms is not None and call.duration_seconds is None:
                call.duration_seconds = round(duration_ms / 1000)
            if call.status not in TERMINAL:
                call.status = "completed" if reason in GOOD_END_REASONS else "failed"
            if reason == "transferred" and call.outcome is None:
                call.outcome = "transferred"
            call.updated_at = now
            session.add(CallEvent(call_id=call_id, event="session.end", at=now, detail=reason))
            session.commit()

    def apply_event(self, session: Session, data: CallEventData) -> None:
        """Applies one `call.*` webhook event inside the caller's transaction."""
        call = _ensure(session, data.call_id, data.at)
        status = CALL_EVENTS[data.event]
        call.mode = data.mode or call.mode
        call.to_number = call.to_number or data.number
        if data.event == "call.initiated":
            call.started_at = min(call.started_at, data.at)
        if RANK[status] > RANK.get(call.status, 0):
            call.status = status
        if data.event == "call.answered":
            call.answered_at = call.answered_at or data.at
        if status in TERMINAL:
            call.ended_at = call.ended_at or data.at
        if data.duration_seconds is not None:
            call.duration_seconds = data.duration_seconds
        if data.event == "call.failed" and data.reason:
            call.failure_reason = data.reason
        call.updated_at = max(call.updated_at, data.at)
        session.add(CallEvent(call_id=data.call_id, event=data.event, at=data.at, detail=data.reason))

    def list_calls(self, limit: int = 100) -> list[Call]:
        with self.db.session() as session:
            return list(session.scalars(select(Call).order_by(Call.started_at.desc(), Call.id).limit(limit)))

    def detail(self, call_id: str) -> tuple[Call, list[CallTurn], list[CallEvent]] | None:
        with self.db.session() as session:
            call = session.get(Call, call_id)
            if call is None:
                return None
            turns = list(session.scalars(select(CallTurn).where(CallTurn.call_id == call_id).order_by(CallTurn.id)))
            events = list(
                session.scalars(
                    select(CallEvent).where(CallEvent.call_id == call_id).order_by(CallEvent.at, CallEvent.id)
                )
            )
            return call, turns, events

    def count_since(self, since: datetime) -> int:
        with self.db.session() as session:
            return session.scalar(select(func.count()).select_from(Call).where(Call.started_at >= since)) or 0

    def session_known(self, session_id: str) -> bool:
        """Whether a call already ran under this session id. A session is never resumed on a connection that Sent
        opened, so a second start with the same id is a replay."""
        with self.db.session() as session:
            return session.scalar(select(Call.id).where(Call.session_id == session_id).limit(1)) is not None

    def prune_batch(self, older_than: datetime, batch: int = 500) -> int:
        """Deletes up to `batch` ended calls that ended before `older_than`, oldest first. Their turns and events go
        with them through the foreign key cascade. A call that has not ended is never touched."""
        if batch < 1:
            raise ValueError("The batch size must be at least 1.")
        with self.db.session() as session:
            ids = list(
                session.scalars(
                    select(Call.id)
                    .where(Call.status.in_(TERMINAL), Call.ended_at.is_not(None), Call.ended_at < older_than)
                    .order_by(Call.ended_at, Call.id)
                    .limit(batch)
                )
            )
            if ids:
                session.execute(delete(Call).where(Call.id.in_(ids)))
                session.commit()
            return len(ids)

    def prune(self, older_than: datetime, batch: int = 500) -> int:
        """Deletes every ended call that ended before `older_than`, one short transaction per batch so SQLite does not
        hold its write lock for long. Returns how many calls were deleted."""
        total = 0
        while True:
            removed = self.prune_batch(older_than, batch)
            total += removed
            if removed < batch:
                return total

    def count_active(self, since: datetime) -> int:
        """Calls that started after `since` and have not ended. It reads the database, so every instance agrees."""
        with self.db.session() as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(Call)
                    .where(Call.status == "in_progress", Call.ended_at.is_(None), Call.started_at >= since)
                )
                or 0
            )
