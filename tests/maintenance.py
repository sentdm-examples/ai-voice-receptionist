"""Helpers shared by the tenant line tests."""

from __future__ import annotations

from receptionist.models import WorkOrder
from receptionist.schedule import find_rule
from receptionist.workorders import ReportResult, SafetyAnswers, decide_triage

from .conftest import CALLER, World

NO = SafetyAnswers(False, False, False, False)
GAS = SafetyAnswers(True, False, False, False)


def report(
    world: World,
    *,
    phone: str = CALLER,
    unit: str = "4B",
    category: str = "Pests",
    description: str = "Ants in the kitchen",
    safety: SafetyAnswers = NO,
    callback: str | None = None,
    name: str = "Maria Lopez",
    call_id: str | None = "call_1",
    text_phone: str = "",
) -> ReportResult:
    """Logs a work order through the service, the way report_issue does after its checks."""
    triage = decide_triage(find_rule(world.settings.triage_rules, category), safety)
    number = CALLER if callback is None else callback
    return world.state.work_orders.report(
        phone=phone,
        callback_phone=number,
        tenant_name=name,
        unit=unit,
        triage=triage,
        description=description,
        safety=safety,
        call_id=call_id,
        text_phone=text_phone,
    )


def stored(world: World, ticket: str) -> WorkOrder:
    found = world.state.work_orders.get(ticket)
    assert found is not None
    return found
