from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from .models import Call, CallEvent, CallTurn, OfficeMessage, WorkOrder
from .phone import mask_phone
from .readiness import Check
from .voice import AgentStatus

FAILED_TEXT = frozenset({"failed", "blocked", "filtered"})


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class LoginBody(CamelModel):
    password: str = ""


class ConfigView(CamelModel):
    business_name: str
    timezone: str
    sandbox: bool
    hours: str
    front_desk: bool


class SummaryView(CamelModel):
    calls_today: int
    active_calls: int
    open_work_orders: int
    open_messages: int
    emergencies_open: int
    needs_office: int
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


class WorkOrderView(CamelModel):
    ticket: str
    tenant_name: str
    unit: str
    category: str
    urgency: str
    action: str
    status: str
    open: bool
    phone: str
    callback_phone: str
    needs_office: bool
    needs_office_reason: str | None
    sms_status: str
    sms_reason: str | None
    sms_channel: str | None
    call_id: str | None
    revision: int
    created_at: datetime
    updated_at: datetime


class WorkOrderDetailView(WorkOrderView):
    description: str
    safety_answers: dict[str, bool]
    phone_full: str
    callback_phone_full: str
    sms_template: str | None
    sms_attempts: int
    sms_message_id: str | None


class StatusBody(CamelModel):
    status: Literal["open", "in_progress", "scheduled", "resolved", "cancelled"]


class OfficeMessageView(CamelModel):
    reference: str
    caller_name: str
    topic: str
    status: str
    open: bool
    phone: str
    callback_phone: str
    call_id: str | None
    created_at: datetime
    updated_at: datetime


class OfficeMessageDetailView(OfficeMessageView):
    body: str
    phone_full: str
    callback_phone_full: str


class MessageStatusBody(CamelModel):
    status: Literal["open", "handled"]


class CallDetailView(CallView):
    caller_full: str | None
    number: str | None
    transcript: list[TurnView]
    events: list[EventView]
    work_orders: list[WorkOrderDetailView]
    messages: list[OfficeMessageDetailView]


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


def _work_order_fields(order: WorkOrder) -> dict[str, object]:
    return {
        "ticket": order.ticket,
        "tenant_name": order.tenant_name,
        "unit": order.unit,
        "category": order.category,
        "urgency": order.urgency,
        "action": order.action,
        "status": order.status,
        "open": order.status in ("open", "in_progress", "scheduled"),
        "phone": mask_phone(order.phone) if order.phone else "Hidden number",
        "callback_phone": mask_phone(order.callback_phone) if order.callback_phone else "None given",
        "needs_office": order.needs_office,
        "needs_office_reason": order.needs_office_reason,
        "sms_status": order.sms_status,
        "sms_reason": order.sms_reason,
        "sms_channel": order.sms_channel,
        "call_id": order.call_id,
        "revision": order.revision,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def work_order_view(order: WorkOrder) -> WorkOrderView:
    return WorkOrderView.model_validate(_work_order_fields(order))


def _safety_answers(stored: str) -> dict[str, bool]:
    try:
        found = json.loads(stored)
    except ValueError:
        return {}
    if not isinstance(found, dict):
        return {}
    return {str(key): value for key, value in found.items() if isinstance(value, bool)}


def work_order_detail(order: WorkOrder) -> WorkOrderDetailView:
    return WorkOrderDetailView.model_validate(
        {
            **_work_order_fields(order),
            "description": order.description,
            "safety_answers": _safety_answers(order.safety_answers),
            "phone_full": order.phone,
            "callback_phone_full": order.callback_phone,
            "sms_template": order.sms_template,
            "sms_attempts": order.sms_attempts,
            "sms_message_id": order.sms_message_id,
        }
    )


def _message_fields(message: OfficeMessage) -> dict[str, object]:
    return {
        "reference": message.reference,
        "caller_name": message.caller_name,
        "topic": message.topic,
        "status": message.status,
        "open": message.status == "open",
        "phone": mask_phone(message.phone) if message.phone else "Hidden number",
        "callback_phone": mask_phone(message.callback_phone) if message.callback_phone else "None given",
        "call_id": message.call_id,
        "created_at": message.created_at,
        "updated_at": message.updated_at,
    }


def office_message_view(message: OfficeMessage) -> OfficeMessageView:
    return OfficeMessageView.model_validate(_message_fields(message))


def office_message_detail(message: OfficeMessage) -> OfficeMessageDetailView:
    return OfficeMessageDetailView.model_validate(
        {
            **_message_fields(message),
            "body": message.body,
            "phone_full": message.phone,
            "callback_phone_full": message.callback_phone,
        }
    )


def call_detail(
    call: Call,
    turns: list[CallTurn],
    events: list[CallEvent],
    orders: list[WorkOrder],
    messages: list[OfficeMessage],
) -> CallDetailView:
    return CallDetailView.model_validate(
        {
            **call_view(call).model_dump(),
            "caller_full": call.from_number,
            "number": call.to_number,
            "transcript": [TurnView(speaker=t.speaker, text=t.text, at=t.at) for t in turns],
            "events": [EventView(event=e.event, at=e.at, detail=e.detail) for e in events],
            "work_orders": [work_order_detail(order) for order in orders],
            "messages": [office_message_detail(message) for message in messages],
        }
    )


def check_view(check: Check) -> CheckView:
    return CheckView(id=check.id, label=check.label, status=check.status, detail=check.detail, fix=check.fix)


def status_view(status: AgentStatus) -> AgentStatusView:
    return AgentStatusView(state=status.state, detail=status.detail, since=status.since)
