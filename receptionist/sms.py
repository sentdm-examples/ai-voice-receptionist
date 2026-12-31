from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import update

from .db import Database
from .errors import ambiguous_failure, explain_exception
from .messages import replay_unapplied
from .models import WorkOrder
from .phone import is_e164, mask_phone
from .sentclient import SendRequest, SmsGateway, resolve_template
from .workorders import STATUS_WORDS, WorkOrderService

log = logging.getLogger("receptionist")

RETRYABLE_TEXT = frozenset({"failed", "blocked", "filtered", "cancelled", "pending"})
NEXT_STEP = {
    "transfer": "It is marked as an emergency. If anyone is in danger, leave the building and call 911.",
    "alert": "It is marked urgent for the on-call team.",
    "next_day": "The office will follow up on the next business day.",
}
STATUS_TEXT = {
    "open": "The request is open again.",
    "in_progress": "A technician is working on it.",
    "scheduled": "A visit is scheduled and the office will confirm the time.",
    "resolved": "The work is finished.",
    "cancelled": "The request was cancelled.",
}
HIDDEN_CALLER = "hidden"
ALERT_DESCRIPTION_CHARS = 100


def alert_description(description: str) -> str:
    """The problem on one line and short enough for a text. A ticket joined by a later report holds several lines."""
    return " ".join(description.split())[:ALERT_DESCRIPTION_CHARS]


@dataclass(frozen=True)
class SmsOutcome:
    ok: bool
    detail: str
    skipped: bool = False


def work_order_key(order: WorkOrder) -> str:
    base = f"workorder-{order.ticket}-r{order.revision}"
    return base if order.sms_attempts == 0 else f"{base}-a{order.sms_attempts}"


class WorkOrderSms:
    """The ticket texts: a confirmation when a ticket is logged, a status update when the office changes it, and an
    alert to the on-call number for an urgent ticket."""

    def __init__(
        self,
        db: Database,
        gateway: SmsGateway,
        work_orders: WorkOrderService,
        *,
        business_name: str,
        confirmation_templates: list[str],
        update_templates: list[str],
        alert_templates: list[str],
        on_call: str | None,
    ) -> None:
        self.db = db
        self.gateway = gateway
        self.work_orders = work_orders
        self.business_name = business_name
        self.confirmation_templates = confirmation_templates
        self.update_templates = update_templates
        self.alert_templates = alert_templates
        self.on_call = on_call

    def parameters(self, order: WorkOrder) -> dict[str, str]:
        common = {
            "tenant_name": order.tenant_name,
            "business_name": self.business_name,
            "ticket_number": order.ticket,
            "unit": order.unit,
        }
        if order.revision == 1:
            return {**common, "next_step": NEXT_STEP.get(order.action, NEXT_STEP["next_day"])}
        return {
            **common,
            "status_text": STATUS_TEXT.get(order.status, f"The request is now {STATUS_WORDS[order.status]}."),
        }

    def send(self, ticket: str) -> SmsOutcome:
        """Texts the confirmation or the status update of the current revision. A failure is saved on the work order
        and never raised, and a text that already went out for this revision is not sent a second time."""
        order = self.work_orders.get(ticket)
        if order is None:
            return SmsOutcome(False, "The ticket does not exist, so no text was sent.", skipped=True)
        if order.sms_status not in RETRYABLE_TEXT:
            return SmsOutcome(
                True, "The text for this ticket was already sent, so it was not sent again.", skipped=True
            )
        if not is_e164(order.text_to):
            reason = "The ticket has no valid phone number, so no text was sent."
            self._save(order, status="skipped", template=None, code="no_valid_phone", reason=reason, attempt=False)
            return SmsOutcome(False, reason, skipped=True)
        candidates = self.confirmation_templates if order.revision == 1 else self.update_templates
        template = resolve_template(self.gateway, candidates)
        request = SendRequest(
            to=order.text_to,
            template=template,
            parameters=self.parameters(order),
            idempotency_key=work_order_key(order),
        )
        try:
            message_id = self.gateway.send(request)
        except Exception as exc:
            explained = explain_exception(exc)
            log.warning(
                "Text for work order %s to %s failed: %s", order.ticket, mask_phone(order.text_to), explained.message
            )
            self._save(
                order,
                status="failed",
                template=template,
                code=explained.code,
                reason=explained.text(),
                # An ambiguous failure keeps the key: the retry may be a replay.
                attempt=not ambiguous_failure(exc),
            )
            return SmsOutcome(False, explained.message)
        try:
            self._save(order, status="queued", template=template, message_id=message_id)
        except Exception:
            log.exception(
                "Text %s was accepted by Sent but could not be saved on work order %s.", message_id, order.ticket
            )
        return SmsOutcome(True, "The ticket text was sent.")

    def alert(self, ticket: str) -> SmsOutcome:
        """Texts the on-call number about an urgent ticket. When that cannot be done the ticket is flagged for the
        office, so an urgent request never waits unseen."""
        order = self.work_orders.get(ticket)
        if order is None:
            return SmsOutcome(False, "The ticket does not exist, so no alert was sent.", skipped=True)
        number = self.work_orders.schedule.on_call_number(self.work_orders.clock.now(), self.on_call or "")
        if not number:
            self.work_orders.mark_needs_office(order.ticket, "Urgent ticket, and no on-call number is set.")
            return SmsOutcome(False, "No on-call number is set, so no alert was sent.", skipped=True)
        template = resolve_template(self.gateway, self.alert_templates)
        request = SendRequest(
            to=number,
            template=template,
            parameters={
                "business_name": self.business_name,
                "ticket_number": order.ticket,
                "unit": order.unit,
                "category": order.category,
                "tenant_name": order.tenant_name,
                "caller_id": order.phone or HIDDEN_CALLER,
                "description": alert_description(order.description),
            },
            idempotency_key=f"workorder-{order.ticket}-alert-{order.urgency}",
        )
        try:
            self.gateway.send(request)
        except Exception as exc:
            explained = explain_exception(exc)
            log.warning("On-call alert for work order %s failed: %s", order.ticket, explained.message)
            self.work_orders.mark_needs_office(order.ticket, "The text to the on-call number failed.")
            return SmsOutcome(False, explained.message)
        return SmsOutcome(True, "The on-call alert was sent.")

    def _save(
        self,
        order: WorkOrder,
        *,
        status: str,
        template: str | None,
        message_id: str | None = None,
        code: str | None = None,
        reason: str | None = None,
        attempt: bool = True,
    ) -> None:
        now = self.work_orders.clock.now()
        with self.db.session() as session:
            result = session.execute(
                update(WorkOrder)
                .where(WorkOrder.id == order.id, WorkOrder.revision == order.revision)
                .values(
                    sms_status=status,
                    sms_template=template,
                    sms_message_id=message_id,
                    sms_attempts=WorkOrder.sms_attempts + (1 if attempt else 0),
                    sms_status_at=now,
                    sms_reason_code=code,
                    sms_reason=reason,
                    updated_at=now,
                )
            )
            if message_id and result.rowcount:  # type: ignore[attr-defined]
                replay_unapplied(session, message_id)
            session.commit()
