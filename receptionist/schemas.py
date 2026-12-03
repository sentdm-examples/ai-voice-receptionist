from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from .models import Appointment, Call, CallEvent, CallTurn
from .phone import mask_phone
from .readiness import Check
from .schedule import Schedule, format_date_short, format_time
from .voice import AgentStatus

FAILED_TEXT = frozenset({"failed", "blocked", "filtered"})


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class LoginBody(CamelModel):
    password: str = ""


class ServiceView(CamelModel):
    name: str
    minutes: int


class ConfigView(CamelModel):
    business_name: str
    timezone: str
    sandbox: bool
    hours: str
    services: list[ServiceView]
    front_desk: bool


class SummaryView(CamelModel):
    calls_today: int
    active_calls: int
    upcoming_appointments: int
    texts_failed: int


class WebCallView(CamelModel):
    available: bool
    number: str | None
    code: str | None
    reason: str | None


class CheckView(CamelModel):
    id: str
    label: str
    status: str
    detail: str
    fix: str | None


class AgentStatusView(CamelModel):
    state: str
    detail: str
    since: datetime


class ReadinessView(CamelModel):
    status: str
    checks: list[CheckView]
    agent: AgentStatusView
    active_calls: int
    checked_at: datetime


class CallView(CamelModel):
    id: str
    caller: str
    status: str
    outcome: str | None
    end_reason: str | None
    failure_reason: str | None
    turns: int
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: int | None


class TurnView(CamelModel):
    speaker: str
    text: str
    at: datetime


class EventView(CamelModel):
    event: str
    at: datetime
    detail: str | None


class AppointmentView(CamelModel):
    id: str
    customer_name: str
    service: str
    starts_at: datetime
    local_date: str
    local_time: str
    phone: str
    sms_phone: str
    status: str
    upcoming: bool
    sms_status: str
    sms_reason: str | None
    sms_channel: str | None
    call_id: str | None
    revision: int


class AppointmentDetailView(AppointmentView):
    phone_full: str
    sms_phone_full: str
    sms_template: str | None
    sms_attempts: int
    sms_message_id: str | None
    created_at: datetime


class CallDetailView(CallView):
    caller_full: str | None
    number: str | None
    transcript: list[TurnView]
    events: list[EventView]
    appointments: list[AppointmentDetailView]


def call_view(call: Call) -> CallView:
    return CallView(
        id=call.id,
        caller=mask_phone(call.from_number),
        status=call.status,
        outcome=call.outcome,
        end_reason=call.end_reason,
        failure_reason=call.failure_reason,
        turns=call.turns,
        started_at=call.started_at,
        ended_at=call.ended_at,
        duration_seconds=call.duration_seconds,
    )


def appointment_fields(appointment: Appointment, schedule: Schedule, now: datetime) -> dict[str, object]:
    local = schedule.local(appointment.starts_at)
    return {
        "id": appointment.id,
        "customer_name": appointment.customer_name,
        "service": appointment.service,
        "starts_at": appointment.starts_at,
        "local_date": format_date_short(local.date()),
        "local_time": format_time(local),
        "phone": mask_phone(appointment.phone),
        "sms_phone": mask_phone(appointment.sms_phone),
        "status": appointment.status,
        "upcoming": appointment.status == "booked" and appointment.ends_at > now,
        "sms_status": appointment.sms_status,
        "sms_reason": appointment.sms_reason,
        "sms_channel": appointment.sms_channel,
        "call_id": appointment.call_id,
        "revision": appointment.revision,
    }


def appointment_view(appointment: Appointment, schedule: Schedule, now: datetime) -> AppointmentView:
    return AppointmentView.model_validate(appointment_fields(appointment, schedule, now))


def appointment_detail(appointment: Appointment, schedule: Schedule, now: datetime) -> AppointmentDetailView:
    return AppointmentDetailView.model_validate(
        {
            **appointment_fields(appointment, schedule, now),
            "phone_full": appointment.phone,
            "sms_phone_full": appointment.sms_phone,
            "sms_template": appointment.sms_template,
            "sms_attempts": appointment.sms_attempts,
            "sms_message_id": appointment.sms_message_id,
            "created_at": appointment.created_at,
        }
    )


def call_detail(
    call: Call,
    turns: list[CallTurn],
    events: list[CallEvent],
    appointments: list[Appointment],
    schedule: Schedule,
    now: datetime,
) -> CallDetailView:
    base = call_view(call).model_dump()
    return CallDetailView.model_validate(
        {
            **base,
            "caller_full": call.from_number,
            "number": call.to_number,
            "transcript": [TurnView(speaker=t.speaker, text=t.text, at=t.at) for t in turns],
            "events": [EventView(event=e.event, at=e.at, detail=e.detail) for e in events],
            "appointments": [appointment_detail(a, schedule, now) for a in appointments],
        }
    )


def check_view(check: Check) -> CheckView:
    return CheckView(id=check.id, label=check.label, status=check.status, detail=check.detail, fix=check.fix)


def status_view(status: AgentStatus) -> AgentStatusView:
    return AgentStatusView(state=status.state, detail=status.detail, since=status.since)
