from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import update

from .appointments import AppointmentService
from .clock import Clock
from .db import Database
from .errors import ambiguous_failure, explain_exception
from .messages import replay_unapplied
from .models import Appointment, utcnow
from .phone import mask_phone
from .schedule import Schedule, format_date_short, format_time
from .sentclient import SendRequest, SmsGateway, resolve_template

log = logging.getLogger("receptionist")


@dataclass(frozen=True)
class SmsOutcome:
    ok: bool
    detail: str
    skipped: bool = False


def idempotency_key(appointment: Appointment) -> str:
    base = f"appointment-{appointment.id}-r{appointment.revision}"
    return base if appointment.sms_attempts == 0 else f"{base}-a{appointment.sms_attempts}"


class SmsService:
    def __init__(
        self,
        db: Database,
        gateway: SmsGateway,
        appointments: AppointmentService,
        schedule: Schedule,
        clock: Clock,
        *,
        business_name: str,
        confirmation_templates: list[str],
        reschedule_templates: list[str],
    ) -> None:
        self.db = db
        self.gateway = gateway
        self.appointments = appointments
        self.schedule = schedule
        self.clock = clock
        self.business_name = business_name
        self.confirmation_templates = confirmation_templates
        self.reschedule_templates = reschedule_templates

    def parameters(self, appointment: Appointment) -> dict[str, str]:
        local = self.schedule.local(appointment.starts_at)
        return {
            "customer_name": appointment.customer_name,
            "business_name": self.business_name,
            "appointment_date": format_date_short(local.date()),
            "appointment_time": format_time(local),
            "service_name": appointment.service,
        }

    def send(self, appointment_id: str) -> SmsOutcome:
        """Texts the appointment details. A failure is saved on the appointment and never raised."""
        appointment = self.appointments.get(appointment_id)
        if appointment is None or appointment.status != "booked":
            return SmsOutcome(False, "The appointment is no longer active, so no text was sent.", skipped=True)
        candidates = self.confirmation_templates if appointment.revision == 1 else self.reschedule_templates
        template = resolve_template(self.gateway, candidates)
        request = SendRequest(
            to=appointment.sms_phone,
            template=template,
            parameters=self.parameters(appointment),
            idempotency_key=idempotency_key(appointment),
        )
        try:
            message_id = self.gateway.send(request)
        except Exception as exc:
            explained = explain_exception(exc)
            log.warning(
                "Confirmation text for appointment %s to %s failed: %s",
                appointment.id,
                mask_phone(appointment.sms_phone),
                explained.message,
            )
            self._save(
                appointment,
                status="failed",
                template=template,
                code=explained.code,
                reason=explained.text(),
                # An ambiguous failure keeps the key: the retry may be a replay.
                count_attempt=not ambiguous_failure(exc),
            )
            return SmsOutcome(False, explained.message)
        try:
            self._save(appointment, status="queued", template=template, message_id=message_id)
        except Exception:
            log.exception(
                "Text %s was accepted by Sent but could not be saved on appointment %s.", message_id, appointment.id
            )
        return SmsOutcome(True, "The confirmation text was sent.")

    def _save(
        self,
        appointment: Appointment,
        *,
        status: str,
        template: str,
        message_id: str | None = None,
        code: str | None = None,
        reason: str | None = None,
        count_attempt: bool = True,
    ) -> None:
        with self.db.session() as session:
            result = session.execute(
                update(Appointment)
                .where(
                    Appointment.id == appointment.id,
                    Appointment.revision == appointment.revision,
                    Appointment.status == "booked",
                )
                .values(
                    sms_status=status,
                    sms_template=template,
                    sms_message_id=message_id,
                    sms_attempts=Appointment.sms_attempts + (1 if count_attempt else 0),
                    sms_status_at=utcnow(),
                    sms_reason_code=code,
                    sms_reason=reason,
                    updated_at=utcnow(),
                )
            )
            if message_id and result.rowcount:  # type: ignore[attr-defined]
                replay_unapplied(session, message_id)
            session.commit()
