"""Ticket texts: sent once, kept on failure, keyed by the ticket and its revision, and shown to the office."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pytest
import sent_dm
from sqlalchemy import update

from receptionist.errors import AcceptedWithoutId
from receptionist.models import WorkOrder

from .conftest import APPROVED, CALLER, ON_CALL, OTHER, Env, World
from .maintenance import GAS, report, stored
from .test_sms import api_error


def timeout() -> sent_dm.APITimeoutError:
    """The failure Sent never answers: the send may or may not have landed."""
    return sent_dm.APITimeoutError(request=httpx.Request("POST", "https://api.sent.dm/v3/messages"))


def force(world: World, ticket: str, **values: object) -> None:
    """Writes columns straight to the row, to set up data the tools would never produce."""
    with world.state.db.session() as session:
        order = world.state.work_orders.get(ticket)
        assert order is not None
        session.execute(update(WorkOrder).where(WorkOrder.id == order.id).values(**values))
        session.commit()


def test_the_confirmation_carries_the_five_template_parameters(world: World) -> None:
    order = report(world).work_order
    assert world.state.work_order_sms.send(order.ticket).ok
    [request] = world.sms.requests
    assert request.to == CALLER
    assert request.template == "work_order_confirmation"
    assert request.parameters == {
        "tenant_name": "Maria Lopez",
        "business_name": "Cedar Court Apartments",
        "ticket_number": "WO-1001",
        "unit": "4B",
        "next_step": "The office will follow up on the next business day.",
    }


@pytest.mark.parametrize(
    ("category", "words"),
    [
        ("Active flooding", "call 911"),
        ("No heat", "urgent for the on-call team"),
        ("Pests", "next business day"),
    ],
)
def test_the_next_step_in_the_text_follows_the_action(world: World, category: str, words: str) -> None:
    order = report(world, category=category).work_order
    world.state.work_order_sms.send(order.ticket)
    assert words in world.sms.requests[0].parameters["next_step"]


def test_a_sent_text_is_saved_on_the_ticket(world: World) -> None:
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_message_id, row.sms_template, row.sms_attempts) == (
        "queued",
        "msg-1",
        "work_order_confirmation",
        1,
    )
    assert row.sms_reason is None


def test_the_same_ticket_is_never_texted_twice(world: World) -> None:
    order = report(world).work_order
    service = world.state.work_order_sms
    assert service.send(order.ticket).ok
    again = service.send(order.ticket)
    assert again.ok
    assert again.skipped
    assert "was not sent again" in again.detail
    assert len(world.sms.requests) == 1
    assert stored(world, order.ticket).sms_attempts == 1


def test_a_text_that_was_delivered_is_not_sent_again(world: World) -> None:
    order = report(world).work_order
    force(world, order.ticket, sms_status="delivered")
    assert world.state.work_order_sms.send(order.ticket).skipped
    assert world.sms.requests == []


def test_two_sends_at_the_same_moment_reach_sent_once(world: World) -> None:
    order = report(world).work_order
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda _: world.state.work_order_sms.send(order.ticket), range(6)))
    assert all(outcome.ok for outcome in outcomes)
    assert len(world.sms.requests) == 1
    assert world.sms.requests[0].idempotency_key == "workorder-WO-1001-r1"


def test_a_failed_text_keeps_the_ticket_and_saves_the_failure(world: World) -> None:
    order = report(world).work_order
    world.sms.errors.append(RuntimeError("Sent is down"))
    outcome = world.state.work_order_sms.send(order.ticket)
    assert not outcome.ok
    assert not outcome.skipped
    row = stored(world, order.ticket)
    assert (row.status, row.sms_status, row.sms_attempts) == ("open", "failed", 1)
    assert row.sms_reason
    assert row.sms_message_id is None


def test_a_resend_after_a_failure_uses_a_new_idempotency_key(world: World) -> None:
    order = report(world).work_order
    world.sms.errors.append(api_error(400, "VALIDATION_008"))
    service = world.state.work_order_sms
    service.send(order.ticket)
    assert service.send(order.ticket).ok
    [request] = world.sms.requests
    assert request.idempotency_key == "workorder-WO-1001-r1-a1"
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_attempts, row.sms_reason) == ("queued", 2, None)


def test_a_timeout_keeps_the_key_because_sent_may_have_sent_it(world: World) -> None:
    """A timeout leaves the outcome unknown, so the retry must carry the same key (#10)."""
    order = report(world).work_order
    world.sms.errors.append(timeout())
    service = world.state.work_order_sms
    assert not service.send(order.ticket).ok
    assert service.send(order.ticket).ok
    assert [request.idempotency_key for request in world.sms.requests] == ["workorder-WO-1001-r1"]
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_attempts) == ("queued", 1)


def test_a_server_error_keeps_the_key_as_well(world: World) -> None:
    """A 5xx does not say whether the send was applied, so the key must not rotate (#10)."""
    order = report(world).work_order
    world.sms.errors.append(api_error(503, "INTERNAL_001"))
    service = world.state.work_order_sms
    assert not service.send(order.ticket).ok
    assert service.send(order.ticket).ok
    assert [request.idempotency_key for request in world.sms.requests] == ["workorder-WO-1001-r1"]
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_attempts) == ("queued", 1)


def test_an_answer_without_a_message_id_keeps_the_key(world: World) -> None:
    """Sent accepted the request but named no message id, so the text may exist (#10)."""
    order = report(world).work_order
    world.sms.errors.append(AcceptedWithoutId("Sent accepted the request without a message id."))
    service = world.state.work_order_sms
    assert not service.send(order.ticket).ok
    assert service.send(order.ticket).ok
    assert [request.idempotency_key for request in world.sms.requests] == ["workorder-WO-1001-r1"]
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_attempts) == ("queued", 1)


def test_a_resend_after_success_is_not_possible(world: World) -> None:
    order = report(world).work_order
    service = world.state.work_order_sms
    service.send(order.ticket)
    service.send(order.ticket)
    service.send(order.ticket)
    assert len(world.sms.requests) == 1


def test_a_ticket_without_a_valid_number_is_skipped_quietly(world: World) -> None:
    order = report(world, phone="", callback="", category="Active flooding", safety=GAS).work_order
    outcome = world.state.work_order_sms.send(order.ticket)
    assert not outcome.ok
    assert outcome.skipped
    row = stored(world, order.ticket)
    assert (row.sms_status, row.sms_attempts, row.sms_reason_code) == ("skipped", 0, "no_valid_phone")
    assert world.sms.requests == []


def test_a_number_that_went_bad_in_storage_is_skipped_as_well(world: World) -> None:
    order = report(world).work_order
    force(world, order.ticket, phone="415-555")
    assert world.state.work_order_sms.send(order.ticket).skipped
    assert world.sms.requests == []
    assert stored(world, order.ticket).sms_status == "skipped"


def test_an_unknown_ticket_sends_nothing(world: World) -> None:
    outcome = world.state.work_order_sms.send("WO-9999")
    assert outcome.skipped
    assert world.sms.requests == []


@pytest.mark.parametrize(
    ("status", "words"),
    [
        ("in_progress", "A technician is working on it."),
        ("scheduled", "A visit is scheduled and the office will confirm the time."),
        ("resolved", "The work is finished."),
        ("cancelled", "The request was cancelled."),
    ],
)
def test_a_status_change_sends_the_update_template(world: World, status: str, words: str) -> None:
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    world.state.work_orders.update_status(order.ticket, status)
    assert world.state.work_order_sms.send(order.ticket).ok
    update_request = world.sms.requests[-1]
    assert update_request.template == "work_order_update"
    assert update_request.parameters == {
        "tenant_name": "Maria Lopez",
        "business_name": "Cedar Court Apartments",
        "ticket_number": "WO-1001",
        "unit": "4B",
        "status_text": words,
    }
    assert update_request.idempotency_key == "workorder-WO-1001-r2"


def test_reopening_a_ticket_has_its_own_update_text(world: World) -> None:
    order = report(world).work_order
    service = world.state.work_orders
    service.update_status(order.ticket, "resolved")
    service.update_status(order.ticket, "open")
    world.state.work_order_sms.send(order.ticket)
    assert world.sms.requests[-1].parameters["status_text"] == "The request is open again."


def test_each_status_revision_is_texted_once(world: World) -> None:
    order = report(world).work_order
    texts = world.state.work_order_sms
    service = world.state.work_orders
    texts.send(order.ticket)
    service.update_status(order.ticket, "in_progress")
    texts.send(order.ticket)
    texts.send(order.ticket)
    service.update_status(order.ticket, "resolved")
    texts.send(order.ticket)
    texts.send(order.ticket)
    assert [request.idempotency_key for request in world.sms.requests] == [
        "workorder-WO-1001-r1",
        "workorder-WO-1001-r2",
        "workorder-WO-1001-r3",
    ]


def test_a_failed_update_text_can_be_sent_again_and_is_never_doubled(world: World) -> None:
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    world.state.work_orders.update_status(order.ticket, "scheduled")
    world.sms.errors.append(RuntimeError("down"))
    texts = world.state.work_order_sms
    assert not texts.send(order.ticket).ok
    assert texts.send(order.ticket).ok
    assert texts.send(order.ticket).skipped
    keys = [request.idempotency_key for request in world.sms.requests]
    assert keys == ["workorder-WO-1001-r1", "workorder-WO-1001-r2-a1"]


def test_a_text_for_an_old_revision_does_not_overwrite_the_new_one(world: World) -> None:
    order = report(world).work_order
    real_send = world.sms.send

    def send_then_change(request: object) -> str:
        message_id = real_send(request)  # type: ignore[arg-type]
        world.state.work_orders.update_status(order.ticket, "in_progress")
        return message_id

    world.sms.send = send_then_change  # type: ignore[method-assign]
    world.state.work_order_sms.send(order.ticket)
    row = stored(world, order.ticket)
    assert (row.revision, row.sms_status, row.sms_message_id) == (2, "pending", None)


def test_the_template_names_come_from_the_settings(make_world: Callable[..., World]) -> None:
    world = make_world(
        template_work_order="my_ticket",
        template_work_order_update="my_update",
        template_work_order_alert="my_alert",
    )
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    world.state.work_orders.update_status(order.ticket, "resolved")
    world.state.work_order_sms.send(order.ticket)
    assert [request.template for request in world.sms.requests] == ["my_ticket", "my_update"]


def test_an_approved_template_in_the_list_wins(make_world: Callable[..., World]) -> None:
    world = make_world(template_work_order="first_choice,second_choice")
    world.sms.statuses = {**APPROVED, "first_choice": "PENDING", "second_choice": "APPROVED"}
    order = report(world).work_order
    world.state.work_order_sms.send(order.ticket)
    assert world.sms.requests[0].template == "second_choice"


def test_the_alert_goes_to_the_on_call_number_only(world: World) -> None:
    order = report(world, category="Lockout").work_order
    outcome = world.state.work_order_sms.alert(order.ticket)
    assert outcome.ok
    [request] = world.sms.requests
    assert request.to == ON_CALL
    assert request.template == "work_order_alert"
    assert request.parameters == {
        "business_name": "Cedar Court Apartments",
        "ticket_number": "WO-1001",
        "unit": "4B",
        "category": "Lockout",
        "tenant_name": "Maria Lopez",
        "caller_id": CALLER,
        "description": "Ants in the kitchen",
    }
    assert stored(world, order.ticket).sms_status == "pending"


def test_an_alert_that_cannot_be_sent_flags_the_ticket(world: World) -> None:
    order = report(world, category="Lockout").work_order
    world.sms.errors.append(RuntimeError("down"))
    assert not world.state.work_order_sms.alert(order.ticket).ok
    row = stored(world, order.ticket)
    assert row.needs_office is True
    assert row.needs_office_reason == "The text to the on-call number failed."


def test_an_alert_with_no_on_call_number_flags_the_ticket(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number="")
    order = report(world, category="Lockout").work_order
    outcome = world.state.work_order_sms.alert(order.ticket)
    assert outcome.skipped
    assert world.sms.requests == []
    assert stored(world, order.ticket).needs_office is True


def test_the_alert_for_an_unknown_ticket_is_skipped(world: World) -> None:
    assert world.state.work_order_sms.alert("WO-9999").skipped


def test_the_alert_is_keyed_by_ticket_and_urgency(world: World) -> None:
    order = report(world, category="No heat").work_order
    world.state.work_order_sms.alert(order.ticket)
    world.state.work_order_sms.alert(order.ticket)
    assert len(world.sms.requests) == 1
    assert world.sms.requests[0].idempotency_key == "workorder-WO-1001-alert-urgent"


def test_a_delivery_event_moves_the_text_status_of_the_ticket(env: Env) -> None:
    order = report(env).work_order
    env.state.work_order_sms.send(order.ticket)
    assert env.message_event("msg-1", "sent", channel="sms").status_code == 200
    assert env.message_event("msg-1", "delivered", channel="sms").status_code == 200
    row = stored(env, order.ticket)
    assert (row.sms_status, row.sms_channel) == ("delivered", "sms")


def test_a_failure_event_saves_the_reason_on_the_ticket(env: Env) -> None:
    order = report(env).work_order
    env.state.work_order_sms.send(order.ticket)
    env.message_event("msg-1", "failed", reason_code="DELIVERY_004", reason="Blocked")
    row = stored(env, order.ticket)
    assert row.sms_status == "failed"
    assert row.sms_reason


def test_a_status_never_moves_backwards(env: Env) -> None:
    order = report(env).work_order
    env.state.work_order_sms.send(order.ticket)
    env.message_event("msg-1", "delivered")
    env.message_event("msg-1", "sent")
    assert stored(env, order.ticket).sms_status == "delivered"


def test_an_event_that_arrives_before_the_message_id_is_saved_is_applied_afterwards(env: Env) -> None:
    order = report(env).work_order
    assert env.message_event("msg-1", "delivered").json()["result"] == "stored"
    env.state.work_order_sms.send(order.ticket)
    assert stored(env, order.ticket).sms_status == "delivered"


def test_an_event_changes_only_the_ticket_that_owns_the_message(env: Env) -> None:
    other = report(env, phone=OTHER, unit="2C", name="Liam Walker").work_order
    env.state.work_order_sms.send(other.ticket)
    order = report(env).work_order
    env.state.work_order_sms.send(order.ticket)
    env.message_event("msg-2", "delivered")
    assert stored(env, order.ticket).sms_status == "delivered"
    assert stored(env, other.ticket).sms_status == "queued"


SCHEDULE = "Mon-Thu:+12125550100; Fri-Sun:+12125550101"
MON_NUMBER = "+12125550100"
FRI_NUMBER = "+12125550101"
FRIDAY = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
MONDAY = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
MONDAY_AFTER_MIDNIGHT = datetime(2026, 12, 7, 7, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("moment", "number"),
    [(FRIDAY, FRI_NUMBER), (MONDAY, MON_NUMBER), (MONDAY_AFTER_MIDNIGHT, FRI_NUMBER)],
)
def test_an_urgent_alert_goes_to_the_weekday_number(
    make_world: Callable[..., World], moment: datetime, number: str
) -> None:
    world = make_world(on_call_schedule=SCHEDULE)
    world.clock.set(moment)
    order = report(world, category="Lockout").work_order
    outcome = world.state.work_order_sms.alert(order.ticket)
    assert outcome.ok
    [request] = world.sms.requests
    assert request.to == number
    assert world.state.manager.fallback() == (number, "the on-call team")


def test_an_urgent_alert_on_an_unlisted_day_uses_the_fallback(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, on_call_schedule="Fri-Sun:+12125550101")
    world.clock.set(FRIDAY)
    friday = report(world, category="Lockout").work_order
    assert world.state.work_order_sms.alert(friday.ticket).ok
    assert world.sms.requests[-1].to == FRI_NUMBER
    world.clock.set(MONDAY)
    monday = report(world, unit="5C", category="Lockout").work_order
    assert world.state.work_order_sms.alert(monday.ticket).ok
    assert world.sms.requests[-1].to == ON_CALL


def test_an_urgent_alert_with_no_number_for_today_flags_the_ticket(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number="", on_call_schedule="Fri-Sun:+12125550101")
    world.clock.set(FRIDAY)
    friday = report(world, category="Lockout").work_order
    assert world.state.work_order_sms.alert(friday.ticket).ok
    world.clock.set(MONDAY)
    monday = report(world, unit="5C", category="Lockout").work_order
    outcome = world.state.work_order_sms.alert(monday.ticket)
    assert outcome.skipped
    assert stored(world, monday.ticket).needs_office is True
