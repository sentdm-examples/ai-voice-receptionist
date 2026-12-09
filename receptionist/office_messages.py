"""Office messages: what a caller leaves for the office about leasing, rent, a complaint or anything else.

A message is only ever stored. No code here sends a text or reads a number from the model, and the caller ID that
a message is kept under comes from the call, never from an argument of the tool.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timedelta

from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from .clock import Clock
from .config import DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR
from .db import Database
from .models import MESSAGE_OFFSET, OfficeMessage
from .phone import is_e164
from .schedule import RuleViolation
from .workorders import clean_name

TOPICS = ("leasing", "rent", "complaint", "other")
STATUSES = ("open", "handled")
REFERENCE_TEXT = re.compile(r"^(?:MSG[\s-]?)?(\d{4,9})$", re.IGNORECASE)
MIN_BODY = 1
MAX_BODY = 600
REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def clean_topic(raw: str) -> str:
    topic = raw.strip().lower()
    if topic not in TOPICS:
        raise RuleViolation("invalid_topic", f"The topic must be one of {', '.join(TOPICS)}. Pick the one that fits.")
    return topic


def clean_body(raw: str) -> str:
    """The message text with its spaces tidied. A control or format character, such as a line break, a tab or a
    right to left override, is refused, so the text cannot change how the admin page shows it."""
    if any(unicodedata.category(char) in REFUSED_CATEGORIES for char in raw):
        raise RuleViolation(
            "invalid_message", "The message has characters that cannot be saved. Say it again in plain words."
        )
    body = " ".join(raw.split())
    if len(body) < MIN_BODY:
        raise RuleViolation("invalid_message", "Ask the caller what the message for the office should say.")
    if len(body) > MAX_BODY:
        raise RuleViolation(
            "invalid_message", f"The message is longer than {MAX_BODY} characters. Shorten it to the main points."
        )
    return body


def parse_reference(text: str) -> int | None:
    """The row key behind a reference such as MSG-2001, or None when the text is not a reference."""
    match = REFERENCE_TEXT.match(text.strip())
    if not match:
        return None
    key = int(match.group(1)) - MESSAGE_OFFSET
    return key if key >= 1 else None


def spoken_reference(message: OfficeMessage) -> str:
    return "M S G " + " ".join(str(MESSAGE_OFFSET + message.id))


def _lock_key(phone: str) -> int:
    """A signed 64 bit number for the advisory lock of one phone number."""
    return int.from_bytes(hashlib.sha256(f"office-message:{phone}".encode()).digest()[:8], "big", signed=True)


class OfficeMessageService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        max_per_hour: int = DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR,
    ) -> None:
        self.db = db
        self.clock = clock
        self.max_per_hour = max_per_hour

    def _lock_number(self, session: Session, phone: str) -> None:
        """On Postgres, calls from one number take turns here until their transaction ends, so two messages at once
        cannot both pass the hourly limit. SQLite writes one transaction at a time already."""
        if self.db.engine.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": _lock_key(phone)})

    def create(
        self,
        *,
        phone: str,
        name: str,
        topic: str,
        body: str,
        callback_phone: str = "",
        call_id: str | None = None,
    ) -> OfficeMessage:
        """Stores a message. `phone` is the number the call came from, and is empty when it is hidden. A callback
        number is a note for the office, and it has to be a complete number when it is given.

        A number that already left `max_per_hour` messages in the last hour gets a rule violation instead of
        another one. Calls with a hidden number share one count, so hiding the number is no way round it."""
        if phone and not is_e164(phone):
            raise RuleViolation("invalid_number", "The number of the caller is not a complete phone number.")
        if callback_phone and not is_e164(callback_phone):
            raise RuleViolation(
                "invalid_number",
                "That is not a complete phone number. Ask the caller for the country code and every digit again, "
                "or save the message without a callback number.",
            )
        name = clean_name(name)
        topic = clean_topic(topic)
        body = clean_body(body)
        now = self.clock.now()
        with self.db.session() as session:
            self._lock_number(session, phone)
            if self._recent(session, phone, now) >= self.max_per_hour:
                session.rollback()
                raise RuleViolation(
                    "too_many_messages",
                    "This number has already left the most messages that one number may leave in an hour, so no new "
                    "message was saved. Tell the caller that the office has the earlier messages and will follow "
                    "up. Do not try again.",
                )
            message = OfficeMessage(
                phone=phone,
                caller_name=name,
                callback_phone=callback_phone,
                topic=topic,
                body=body,
                call_id=call_id,
                created_at=now,
                updated_at=now,
            )
            session.add(message)
            session.commit()
            return message

    def _recent(self, session: Session, phone: str, now: datetime) -> int:
        since = now - timedelta(hours=1)
        stmt = (
            select(func.count())
            .select_from(OfficeMessage)
            .where(OfficeMessage.phone == phone, OfficeMessage.created_at >= since)
        )
        return session.scalar(stmt) or 0

    def list_for_admin(self, limit: int) -> list[OfficeMessage]:
        """Open messages first, and the newest first inside each group."""
        rank = case((OfficeMessage.status == "open", 0), else_=1)
        with self.db.session() as session:
            stmt = select(OfficeMessage).order_by(rank, OfficeMessage.created_at.desc(), OfficeMessage.id.desc())
            return list(session.scalars(stmt.limit(limit)))

    def get(self, reference: str) -> OfficeMessage | None:
        """Any message, for the admin page, which is behind the login."""
        key = parse_reference(reference)
        if key is None:
            return None
        with self.db.session() as session:
            return session.get(OfficeMessage, key)

    def update_status(self, reference: str, status: str) -> OfficeMessage:
        """Marks a message handled or opens it again. Only the admin page calls it, behind the login."""
        if status not in STATUSES:
            raise RuleViolation("invalid_status", f"The status must be one of {', '.join(STATUSES)}.")
        key = parse_reference(reference)
        with self.db.session() as session:
            message = session.get(OfficeMessage, key, with_for_update=True) if key is not None else None
            if message is None:
                session.rollback()
                raise RuleViolation("no_message", "There is no message with that reference.")
            if message.status == status:
                session.commit()
                raise RuleViolation("same_status", f"The message is already {status}.")
            message.status = status
            message.updated_at = self.clock.now()
            session.commit()
            return message

    def counts(self) -> dict[str, int]:
        """The number on the summary card."""
        with self.db.session() as session:
            stmt = select(func.count()).select_from(OfficeMessage).where(OfficeMessage.status == "open")
            return {"open": session.scalar(stmt) or 0}
