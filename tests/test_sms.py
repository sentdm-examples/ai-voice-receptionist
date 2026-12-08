from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import sent_dm
from sqlalchemy import select

from receptionist.models import Appointment
from receptionist.schedule import Service
from receptionist.sentclient import SendRequest, pick_template, resolve_template

from .conftest import APPROVED, CALLER, OTHER, FakeSms, World

NY = ZoneInfo("America/New_York")
CHECKUP = Service("Checkup and cleaning", 60)


def start(hour: int = 10, day: int = 3) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=NY).astimezone(UTC)


def booked(world: World, phone: str = CALLER, sms: str | None = None) -> Appointment:
    return world.state.appointments.book(
        phone=phone, sms_phone=sms or phone, name="Emily Carter", service=CHECKUP, start=start(), call_id="call_1"
    ).appointment


def reload(world: World, appointment: Appointment) -> Appointment:
    found = world.state.appointments.get(appointment.id)
    assert found is not None
    return found


def api_error(status: int, code: str) -> sent_dm.APIStatusError:
    import httpx

    request = httpx.Request("POST", "https://api.sent.dm/v3/messages")
    response = httpx.Response(status, request=request, json={"error": {"code": code, "message": "provider text"}})
    cls: Any = {400: sent_dm.BadRequestError, 401: sent_dm.AuthenticationError, 429: sent_dm.RateLimitError}.get(
        status, sent_dm.APIStatusError
    )
    return cls("failed", response=response, body={"error": {"code": code, "message": "provider text"}})  # type: ignore[no-any-return]


def test_the_text_carries_the_five_template_parameters(world: World) -> None:
    appointment = booked(world)
    assert world.state.sms.send(appointment.id).ok
    request = world.sms.requests[0]
    assert request.to == CALLER
    assert request.parameters == {
        "customer_name": "Emily Carter",
        "business_name": "Maple Street Dental",
        "appointment_date": "Dec 3, 2026",
        "appointment_time": "10:00 AM",
        "service_name": "Checkup and cleaning",
    }


def test_the_idempotency_key_is_built_from_the_appointment_id(world: World) -> None:
    appointment = booked(world)
    world.state.sms.send(appointment.id)
    assert world.sms.requests[0].idempotency_key == f"appointment-{appointment.id}-r1"


def test_a_successful_send_saves_the_message_id_and_template(world: World) -> None:
    appointment = booked(world)
    world.state.sms.send(appointment.id)
    saved = reload(world, appointment)
    assert saved.sms_status == "queued"
    assert saved.sms_message_id == "msg-1"
    assert saved.sms_template == "sent_Appointment_Confirmation_1"
    assert saved.sms_attempts == 1


def test_the_text_goes_to_the_number_in_sms_phone_not_the_caller(world: World) -> None:
    appointment = booked(world, sms=OTHER)
    world.state.sms.send(appointment.id)
    assert world.sms.requests[0].to == OTHER
    assert reload(world, appointment).phone == CALLER


def test_a_failed_send_is_saved_and_never_raised(world: World) -> None:
    appointment = booked(world)
    world.sms.errors.append(api_error(400, "DELIVERY_003"))
    outcome = world.state.sms.send(appointment.id)
    assert not outcome.ok
    saved = reload(world, appointment)
    assert saved.status == "booked"
    assert saved.sms_status == "failed"
    assert saved.sms_reason_code == "DELIVERY_003"
    assert "10DLC" in (saved.sms_reason or "")


def test_a_network_failure_is_saved_with_a_plain_reason(world: World) -> None:
    appointment = booked(world)
    world.sms.errors.append(RuntimeError("boom"))
    outcome = world.state.sms.send(appointment.id)
    assert not outcome.ok
    assert "Something went wrong while contacting Sent" in (reload(world, appointment).sms_reason or "")


def test_a_failed_send_leaves_the_appointment_and_its_units_in_place(world: World) -> None:
    appointment = booked(world)
    world.sms.errors.append(api_error(429, "RATE_001"))
    world.state.sms.send(appointment.id)
    assert world.state.appointments.find_active(CALLER) is not None
    assert reload(world, appointment).sms_status == "failed"


def test_a_retry_after_a_failure_uses_a_new_idempotency_key(world: World) -> None:
    appointment = booked(world)
    world.sms.errors.append(RuntimeError("boom"))
    world.state.sms.send(appointment.id)
    world.state.sms.send(appointment.id)
    assert world.sms.requests[0].idempotency_key == f"appointment-{appointment.id}-r1-a1"
    assert reload(world, appointment).sms_status == "queued"


def test_the_same_key_never_sends_two_texts(world: World) -> None:
    appointment = booked(world)
    request = SendRequest(CALLER, "t", {}, f"appointment-{appointment.id}-r1")
    assert world.sms.send(request) == world.sms.send(request)
    assert len(world.sms.requests) == 1


def test_a_reschedule_text_uses_a_new_key_and_the_reschedule_template(world: World) -> None:
    appointment = booked(world)
    world.state.sms.send(appointment.id)
    world.state.appointments.reschedule(CALLER, start(14))
    world.state.sms.send(appointment.id)
    assert [r.idempotency_key for r in world.sms.requests] == [
        f"appointment-{appointment.id}-r1",
        f"appointment-{appointment.id}-r2",
    ]
    assert world.sms.requests[1].template == "sent_Appointment_Reschedule_1"
    assert world.sms.requests[1].parameters["appointment_time"] == "2:00 PM"


def test_no_text_is_sent_for_a_cancelled_appointment(world: World) -> None:
    appointment = booked(world)
    world.state.appointments.cancel(CALLER)
    outcome = world.state.sms.send(appointment.id)
    assert outcome.skipped
    assert world.sms.requests == []


def test_a_text_for_an_unknown_appointment_is_skipped(world: World) -> None:
    assert world.state.sms.send("missing").skipped


def test_a_send_that_succeeds_but_cannot_be_saved_still_counts_as_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    appointment = booked(world)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(world.state.sms, "_save", broken)
    assert world.state.sms.send(appointment.id).ok
    assert len(world.sms.requests) == 1


def test_a_stale_save_does_not_overwrite_a_newer_revision(world: World) -> None:
    appointment = booked(world)
    world.state.appointments.reschedule(CALLER, start(14))
    world.state.sms._save(appointment, status="queued", template="x", message_id="old-message")
    assert reload(world, appointment).sms_message_id is None


@pytest.mark.parametrize(
    ("candidates", "statuses", "expected"),
    [
        (["mine", "sent_a"], {"mine": "APPROVED", "sent_a": "APPROVED"}, "mine"),
        (["mine", "sent_a"], {"mine": "PENDING", "sent_a": "APPROVED"}, "sent_a"),
        (["mine", "sent_a"], {"mine": "PENDING", "sent_a": "PENDING"}, "sent_a"),
        (["mine", "sent_a"], {}, "sent_a"),
        (["mine", "sent_a"], None, "sent_a"),
        (["only"], {"only": "PENDING"}, "only"),
    ],
)
def test_pick_template_uses_the_first_approved_name_or_the_last(
    candidates: list[str], statuses: dict[str, str] | None, expected: str
) -> None:
    assert pick_template(candidates, statuses) == expected


def test_an_unreadable_template_list_falls_back_to_the_last_name(world: World) -> None:
    world.sms.status_error = RuntimeError("no list")
    assert resolve_template(world.sms, ["mine", "sent_a"]) == "sent_a"


def test_a_single_candidate_never_reads_the_template_list(world: World) -> None:
    world.sms.status_error = RuntimeError("must not be called")
    assert resolve_template(world.sms, ["only"]) == "only"


def test_an_approved_custom_template_wins_over_the_sent_one(make_world: Callable[..., World]) -> None:
    world = make_world()
    world.sms.statuses = {**APPROVED, "appointment_confirmation_voice": "APPROVED"}
    appointment = booked(world)
    world.state.sms.send(appointment.id)
    assert world.sms.requests[0].template == "appointment_confirmation_voice"


def test_a_pending_custom_template_falls_back_to_the_sent_template(make_world: Callable[..., World]) -> None:
    world = make_world()
    world.sms.statuses = {**APPROVED, "appointment_confirmation_voice": "PENDING"}
    appointment = booked(world)
    world.state.sms.send(appointment.id)
    assert world.sms.requests[0].template == "sent_Appointment_Confirmation_1"


def test_sandbox_mode_is_a_gateway_setting_not_a_request_field() -> None:
    assert "sandbox" not in SendRequest.__dataclass_fields__
    assert "channel" not in SendRequest.__dataclass_fields__


def test_the_fake_gateway_is_the_only_thing_the_service_needs(world: World) -> None:
    assert isinstance(world.sms, FakeSms)
    with world.state.db.session() as session:
        assert session.scalar(select(Appointment)) is None


def test_a_timeout_reuses_the_key_because_sent_may_have_sent_it(world: World) -> None:
    """A timeout leaves the outcome unknown, so the retry must carry the same key (#10)."""
    import httpx
    from sent_dm import APITimeoutError

    appointment = booked(world)
    request = httpx.Request("POST", "https://api.sent.dm/v3/messages")
    world.sms.errors.append(APITimeoutError(request=request))
    world.state.sms.send(appointment.id)
    world.state.sms.send(appointment.id)
    # FakeSms records only a send that got past its error queue, so the one entry
    # here is the retry: it carries the base key because the first attempt may
    # have reached Sent.
    assert [r.idempotency_key for r in world.sms.requests] == [f"appointment-{appointment.id}-r1"]
    assert reload(world, appointment).sms_status == "queued"


def test_a_definite_rejection_still_rotates_the_key(world: World) -> None:
    """A 4xx is a rejection: nothing was sent, so the retry gets a new key (#10)."""
    appointment = booked(world)
    world.sms.errors.append(api_error(422, "VALIDATION_008"))
    world.state.sms.send(appointment.id)
    world.state.sms.send(appointment.id)
    assert [r.idempotency_key for r in world.sms.requests] == [f"appointment-{appointment.id}-r1-a1"]
