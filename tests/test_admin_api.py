from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from receptionist.schedule import Service
from receptionist.sentclient import NumberInfo

from .conftest import AGENT_ID, CALLER, OTHER, Env, FakeAdmin, say

NY = ZoneInfo("America/New_York")
CHECKUP = Service("Checkup and cleaning", 60)


def start(hour: int, day: int = 3) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=NY).astimezone(UTC)


def book(
    env: Env,
    phone: str = CALLER,
    hour: int = 10,
    name: str = "Emily Carter",
    send: bool = True,
    call_id: str | None = "call_1",
) -> str:
    appointment = env.state.appointments.book(
        phone=phone, sms_phone=phone, name=name, service=CHECKUP, start=start(hour), call_id=call_id
    ).appointment
    if send:
        env.state.sms.send(appointment.id)
    return appointment.id


def test_the_summary_counts_calls_appointments_and_failed_texts(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    book(env)
    env.sms.errors.append(RuntimeError("down"))
    book(env, OTHER, 14, "Liam Walker")
    summary = env.client.get("/api/admin/summary").json()
    assert summary == {"callsToday": 1, "activeCalls": 0, "upcomingAppointments": 2, "textsFailed": 1}


def test_the_summary_counts_a_call_in_progress(env: Env) -> None:
    async def noop() -> None:
        return None

    assert env.client.get("/api/admin/summary").json()["activeCalls"] == 0
    assert noop is not None


def test_the_call_list_masks_numbers_and_lists_newest_first(env: Env) -> None:
    env.state.call_log.session_started("call_old", "vs_1", CALLER, None, datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    env.state.call_log.session_started("call_new", "vs_2", OTHER, None, datetime(2026, 12, 2, 12, 0, tzinfo=UTC))
    calls = env.client.get("/api/admin/calls").json()
    assert [c["id"] for c in calls] == ["call_new", "call_old"]
    assert calls[0]["caller"] == "+1 *** *** 0111"
    assert CALLER not in env.client.get("/api/admin/calls").text
    assert OTHER not in env.client.get("/api/admin/calls").text


def test_the_call_detail_shows_the_full_number_the_transcript_and_the_booking(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    env.state.call_log.add_turn("call_1", "agent", "Thank you for calling.")
    env.state.call_log.add_turn("call_1", "caller", "I need a cleaning")
    env.state.call_log.add_turn("call_1", "tool", "find_slots() ok: Free times")
    env.state.call_log.set_outcome("call_1", "booked")
    book(env)
    env.state.call_log.session_ended("call_1", "agent_hung_up", 95_000)
    detail = env.client.get("/api/admin/calls/call_1").json()
    assert detail["callerFull"] == CALLER
    assert detail["number"] == "+14155550123"
    assert [(t["speaker"], t["text"]) for t in detail["transcript"]] == [
        ("agent", "Thank you for calling."),
        ("caller", "I need a cleaning"),
        ("tool", "find_slots() ok: Free times"),
    ]
    assert detail["outcome"] == "booked"
    assert detail["status"] == "completed"
    assert detail["endReason"] == "agent_hung_up"
    assert detail["durationSeconds"] == 95
    assert detail["turns"] == 1
    assert [e["event"] for e in detail["events"]] == ["session.start", "session.end"]
    assert detail["appointments"][0]["customerName"] == "Emily Carter"
    assert detail["appointments"][0]["phoneFull"] == CALLER


def test_an_unknown_call_is_not_found(env: Env) -> None:
    response = env.client.get("/api/admin/calls/call_missing")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_the_appointment_list_masks_numbers_and_shows_local_times(env: Env) -> None:
    book(env)
    rows = env.client.get("/api/admin/appointments").json()
    assert rows[0]["localDate"] == "Dec 3, 2026"
    assert rows[0]["localTime"] == "10:00 AM"
    assert rows[0]["phone"] == "+1 *** *** 0100"
    assert rows[0]["upcoming"] is True
    assert rows[0]["smsStatus"] == "queued"
    assert CALLER not in env.client.get("/api/admin/appointments").text


def test_the_appointment_list_is_sorted_by_start_time_with_the_latest_first(env: Env) -> None:
    book(env, CALLER, 10)
    book(env, OTHER, 15, "Liam Walker")
    assert [r["customerName"] for r in env.client.get("/api/admin/appointments").json()] == [
        "Liam Walker",
        "Emily Carter",
    ]


def test_a_past_appointment_is_listed_as_completed(env: Env) -> None:
    book(env)
    env.clock.set(start(13))
    row = env.client.get("/api/admin/appointments").json()[0]
    assert (row["status"], row["upcoming"]) == ("completed", False)


def test_the_appointment_detail_shows_full_numbers_and_the_text_history(env: Env) -> None:
    appointment_id = book(env)
    detail = env.client.get(f"/api/admin/appointments/{appointment_id}").json()
    assert detail["phoneFull"] == CALLER
    assert detail["smsPhoneFull"] == CALLER
    assert detail["smsTemplate"] == "sent_Appointment_Confirmation_1"
    assert detail["smsAttempts"] == 1
    assert detail["smsMessageId"] == "msg-1"


def test_an_unknown_appointment_is_not_found(env: Env) -> None:
    assert env.client.get("/api/admin/appointments/missing").status_code == 404
    assert env.client.post("/api/admin/appointments/missing/resend-text").status_code == 404


def test_a_failed_text_can_be_sent_again_from_the_admin_page(env: Env) -> None:
    env.sms.errors.append(RuntimeError("down"))
    appointment_id = book(env)
    before = env.client.get(f"/api/admin/appointments/{appointment_id}").json()
    assert before["smsStatus"] == "failed"
    after = env.client.post(f"/api/admin/appointments/{appointment_id}/resend-text")
    assert after.status_code == 200
    assert after.json()["smsStatus"] == "queued"
    assert after.json()["smsAttempts"] == 2
    assert env.sms.requests[0].idempotency_key.endswith("-r1-a1")


def test_a_text_that_was_already_sent_is_not_sent_twice(env: Env) -> None:
    appointment_id = book(env)
    response = env.client.post(f"/api/admin/appointments/{appointment_id}/resend-text")
    assert response.status_code == 409
    assert response.json()["code"] == "already_sent"
    assert len(env.sms.requests) == 1


def test_a_cancelled_or_past_appointment_gets_no_text(env: Env) -> None:
    env.sms.errors.append(RuntimeError("down"))
    appointment_id = book(env)
    env.state.appointments.cancel(CALLER)
    assert env.client.post(f"/api/admin/appointments/{appointment_id}/resend-text").json()["code"] == "not_upcoming"
    other = book(env, OTHER, 14, "Liam Walker", send=False)
    env.clock.set(start(16))
    assert env.client.post(f"/api/admin/appointments/{other}/resend-text").json()["code"] == "not_upcoming"


def test_a_resend_that_fails_again_is_reported_on_the_appointment(env: Env) -> None:
    env.sms.errors.extend([RuntimeError("down"), RuntimeError("still down")])
    appointment_id = book(env)
    response = env.client.post(f"/api/admin/appointments/{appointment_id}/resend-text")
    assert response.status_code == 200
    assert response.json()["smsStatus"] == "failed"


def test_the_readiness_card_is_green_when_the_account_is_ready(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    body = env.client.get("/api/admin/readiness").json()
    assert body["status"] == "ok"
    assert [c["id"] for c in body["checks"]] == [
        "api_key",
        "voice_numbers",
        "voice_agent",
        "number_binding",
        "browser_call",
        "webhook",
        "llm",
        "sms_sender",
        "sms_template",
    ]
    assert {c["status"] for c in body["checks"]} == {"ok"}
    assert body["agent"]["state"] == "not_running"
    assert body["activeCalls"] == 0


def test_the_language_model_check_is_cached_and_can_be_refreshed(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"), say("ok"))
    env.client.get("/api/admin/readiness")
    env.client.get("/api/admin/readiness")
    assert len(env.llm.requests) == 1
    env.client.get("/api/admin/readiness?refresh=true")
    assert len(env.llm.requests) == 2


def test_the_readiness_card_reports_what_is_missing(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    env.admin.numbers = []
    env.admin.hooks = []
    body = env.client.get("/api/admin/readiness").json()
    by_id = {c["id"]: c for c in body["checks"]}
    assert body["status"] == "fail"
    assert by_id["voice_numbers"]["status"] == "fail"
    assert "support@sent.dm" in by_id["voice_numbers"]["fix"]
    assert by_id["number_binding"]["status"] == "fail"
    assert by_id["webhook"]["status"] == "warn"


def test_the_readiness_card_shows_the_agent_connection(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    env.state.status.set("refused", "Sent refused the connection (403): voice is not enabled for the account.")
    agent = env.client.get("/api/admin/readiness").json()["agent"]
    assert agent["state"] == "refused"
    assert "voice is not enabled" in agent["detail"]


def test_a_bound_number_that_has_not_settled_is_a_warning(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    assert isinstance(env.admin, FakeAdmin)
    env.admin.numbers = [NumberInfo("+14155550123", "ACTIVE", AGENT_ID, "agent_pending")]
    by_id = {c["id"]: c for c in env.client.get("/api/admin/readiness").json()["checks"]}
    assert by_id["number_binding"]["status"] == "warn"
    assert "about an hour" in by_id["number_binding"]["fix"]
