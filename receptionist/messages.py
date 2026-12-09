from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .errors import explain_code
from .models import WebhookEvent, WorkOrder, utcnow

log = logging.getLogger("receptionist")

RANK = {
    "pending": 0,
    "queued": 1,
    "scheduled": 1,
    "routed": 2,
    "sent": 3,
    "failed": 4,
    "filtered": 4,
    "blocked": 4,
    "cancelled": 4,
    "delivered": 5,
    "read": 6,
}
EVENT_STATUSES = frozenset(RANK) - {"pending"}
STICKY = frozenset({"delivered", "read"})
BAD_OUTCOMES = frozenset({"failed", "filtered", "blocked"})
DELIVERY_CHANNELS = frozenset({"sms", "mms", "whatsapp", "rcs"})


@dataclass(frozen=True)
class EventData:
    status: str
    at: datetime
    channel: str | None = None
    reason_code: str | None = None
    reason: str | None = None


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def event_from_payload(document: dict[str, object], fallback_time: datetime) -> EventData | None:
    payload = document.get("payload")
    if not isinstance(payload, dict):
        return None
    name = str(document.get("event") or "")
    status = str(payload.get("message_status") or name.removeprefix("message.")).lower()
    if status not in EVENT_STATUSES:
        return None

    def text(key: str) -> str | None:
        value = payload.get(key)
        return value if isinstance(value, str) and value != "" else None

    channel = (text("channel") or "").lower()
    return EventData(
        status=status,
        at=parse_time(text("updated_at")) or parse_time(document.get("timestamp")) or fallback_time,
        channel=channel if channel in DELIVERY_CHANNELS else None,
        reason_code=text("reason_code"),
        reason=text("reason"),
    )


def _owner(session: Session, message_id: str) -> WorkOrder | None:
    return session.scalar(select(WorkOrder).where(WorkOrder.sms_message_id == message_id).with_for_update())


def apply_message_event(session: Session, message_id: str, data: EventData) -> str:
    """Moves the text status of the work order that owns `message_id`, never backwards."""
    order = _owner(session, message_id)
    if order is None:
        return "unknown_message"
    current = order.sms_status
    if current in STICKY and not (current == "delivered" and data.status == "read"):
        return "ignored"
    if RANK.get(data.status, 0) < RANK.get(current, 0):
        return "ignored"
    if (
        RANK.get(data.status, 0) == RANK.get(current, 0)
        and order.sms_status_at is not None
        and data.at < order.sms_status_at
    ):
        return "ignored"
    order.sms_status = data.status
    order.sms_status_at = data.at
    order.sms_channel = data.channel or order.sms_channel
    if data.status in BAD_OUTCOMES:
        explained = explain_code(data.reason_code, data.reason)
        order.sms_reason_code = explained.code
        order.sms_reason = explained.text()
    else:
        order.sms_reason_code = None
        order.sms_reason = None
    order.updated_at = utcnow()
    return "applied"


def replay_unapplied(session: Session, message_id: str) -> int:
    """Applies events that reached us before the message id was saved on the work order."""
    waiting = session.scalars(
        select(WebhookEvent)
        .where(WebhookEvent.ref == message_id, WebhookEvent.applied.is_(False))
        .order_by(WebhookEvent.received_at)
    ).all()
    count = 0
    for stored in waiting:
        try:
            document = json.loads(stored.payload)
        except ValueError:
            continue
        data = event_from_payload(document, stored.received_at) if isinstance(document, dict) else None
        if data is None:
            continue
        if apply_message_event(session, message_id, data) != "unknown_message":
            stored.applied = True
            count += 1
    return count
