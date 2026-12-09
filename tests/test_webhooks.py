from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from receptionist.models import Call, CallEvent, WebhookEvent, WorkOrder, utcnow
from receptionist.webhooks import handle, prune

from .conftest import AGENT_ID, CALLER, WEBHOOK_KEY, Env
from .maintenance import report, stored

WORKERS = 8


def sign(body: str, webhook_id: str, timestamp: str, key: bytes = WEBHOOK_KEY) -> str:
    digest = hmac.new(key, f"{webhook_id}.{timestamp}.{body}".encode(), hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def get_call(env: Env, call_id: str = "call_1") -> Call | None:
    with env.state.db.session() as session:
        return session.get(Call, call_id)


def event_names(env: Env, call_id: str = "call_1") -> list[str]:
    with env.state.db.session() as session:
        return [
            e.event
            for e in session.scalars(select(CallEvent).where(CallEvent.call_id == call_id).order_by(CallEvent.id))
        ]


def book(env: Env) -> WorkOrder:
    order = report(env).work_order
    env.state.work_order_sms.send(order.ticket)
    return order


def sms_state(env: Env, order: WorkOrder) -> WorkOrder:
    return stored(env, order.ticket)


def valid_document() -> str:
    return json.dumps({"field": "call", "event": "call.initiated", "payload": {"call_id": "call_1", "mode": "agent"}})


def test_a_signed_call_event_creates_the_call(env: Env) -> None:
    response = env.call_event("call.initiated")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "result": "processed"}
    call = get_call(env)
    assert call is not None
    assert call.status == "initiated"
    assert call.to_number == "+14155550123"
    assert call.mode == "agent"


def test_the_full_event_sequence_fills_in_the_call_record(env: Env) -> None:
    env.call_event("call.initiated", updated_at="2026-12-02T15:00:00Z")
    env.call_event("call.answered", updated_at="2026-12-02T15:00:02Z")
    env.call_event("call.agent_connected", updated_at="2026-12-02T15:00:03Z")
    env.call_event("call.completed", updated_at="2026-12-02T15:02:05Z", duration_seconds=123)
    call = get_call(env)
    assert call is not None
    assert call.status == "completed"
    assert call.duration_seconds == 123
    assert call.answered_at == datetime(2026, 12, 2, 15, 0, 2, tzinfo=UTC)
    assert call.ended_at == datetime(2026, 12, 2, 15, 2, 5, tzinfo=UTC)
    assert event_names(env) == ["call.initiated", "call.answered", "call.agent_connected", "call.completed"]


def test_a_failed_call_records_the_reason(env: Env) -> None:
    env.call_event("call.initiated")
    env.call_event("call.failed", reason="agent_unreachable")
    call = get_call(env)
    assert call is not None
    assert (call.status, call.failure_reason) == ("failed", "agent_unreachable")


def test_a_late_answered_event_does_not_move_a_completed_call_backwards(env: Env) -> None:
    env.call_event("call.completed", duration_seconds=40)
    env.call_event("call.answered")
    env.call_event("call.initiated")
    call = get_call(env)
    assert call is not None
    assert call.status == "completed"
    assert call.duration_seconds == 40
    assert len(event_names(env)) == 3


def test_events_that_arrive_out_of_order_keep_the_earliest_start(env: Env) -> None:
    env.call_event("call.answered", updated_at="2026-12-02T15:00:05Z")
    env.call_event("call.initiated", updated_at="2026-12-02T15:00:00Z")
    call = get_call(env)
    assert call is not None
    assert call.started_at == datetime(2026, 12, 2, 15, 0, 0, tzinfo=UTC)
    assert call.status == "answered"


def test_a_repeated_event_id_is_acknowledged_without_a_second_effect(env: Env) -> None:
    at = "2026-12-02T15:00:00Z"
    assert env.call_event("call.initiated", webhook_id="evt_same", updated_at=at).json()["result"] == "processed"
    again = env.call_event("call.initiated", webhook_id="evt_same", updated_at=at)
    assert again.status_code == 200
    assert again.json()["result"] == "duplicate"
    assert event_names(env) == ["call.initiated"]


def test_a_call_for_another_agent_is_ignored(env: Env) -> None:
    response = env.call_event("call.initiated", agent_id="agent_someone_else")
    assert response.json()["result"] == "ignored"
    assert get_call(env) is None


def test_every_call_is_accepted_when_no_agent_id_is_configured(make_env: Callable[..., Env]) -> None:
    env = make_env(sent_voice_agent_id="")
    assert env.call_event("call.initiated", agent_id="agent_any").json()["result"] == "processed"


def test_events_without_a_call_id_or_of_other_kinds_are_acknowledged_and_ignored(env: Env) -> None:
    for document in (
        {"field": "call", "event": "call.initiated", "payload": {}},
        {"field": "call", "event": "call.recording_ready", "payload": {"call_id": "call_1"}},
        {"field": "contact", "event": "contact.opt_out", "payload": {"from": "+14155550100"}},
        {"field": "templates", "event": "templates.approved", "payload": {}},
        {"field": "message", "event": "message.queued", "payload": {}},
    ):
        response = env.post_signed(json.dumps(document))
        assert response.status_code == 200
        assert response.json()["result"] == "ignored"
    assert get_call(env) is None


def test_a_message_event_moves_the_text_status_of_the_order(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "sent", updated_at="2026-12-02T15:00:01Z", channel="sms")
    env.message_event("msg-1", "delivered", updated_at="2026-12-02T15:00:03Z", channel="sms")
    saved = sms_state(env, order)
    assert saved.sms_status == "delivered"
    assert saved.sms_channel == "sms"


def test_a_late_sent_event_cannot_overwrite_delivered(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "delivered", updated_at="2026-12-02T15:00:03Z")
    env.message_event("msg-1", "sent", updated_at="2026-12-02T15:00:01Z")
    env.message_event("msg-1", "queued", updated_at="2026-12-02T15:00:00Z")
    assert sms_state(env, order).sms_status == "delivered"


def test_read_follows_delivered_but_failed_does_not(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "delivered")
    env.message_event("msg-1", "failed", reason_code="DELIVERY_003")
    assert sms_state(env, order).sms_status == "delivered"
    env.message_event("msg-1", "read")
    assert sms_state(env, order).sms_status == "read"


def test_a_failed_message_records_a_plain_reason(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "failed", reason_code="DELIVERY_003", reason="No sender")
    saved = sms_state(env, order)
    assert saved.sms_status == "failed"
    assert saved.sms_reason_code == "DELIVERY_003"
    assert "10DLC" in (saved.sms_reason or "")


def test_a_reroute_ends_on_the_event_that_delivered(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "routed", updated_at="2026-12-02T15:00:01Z", channel="whatsapp")
    env.message_event(
        "msg-1", "failed", updated_at="2026-12-02T15:00:02Z", channel="whatsapp", reason_code="DELIVERY_007"
    )
    env.message_event("msg-1", "queued", updated_at="2026-12-02T15:00:03Z", channel="sms")
    env.message_event("msg-1", "delivered", updated_at="2026-12-02T15:00:04Z", channel="sms")
    saved = sms_state(env, order)
    assert (saved.sms_status, saved.sms_channel, saved.sms_reason_code) == ("delivered", "sms", None)


def test_pseudo_channels_are_not_stored(env: Env) -> None:
    order = book(env)
    env.message_event("msg-1", "queued", channel="auto")
    env.message_event("msg-1", "routed", channel="sent")
    assert sms_state(env, order).sms_channel is None


def test_an_event_for_a_message_not_yet_saved_is_kept_and_applied_later(env: Env) -> None:
    response = env.message_event("msg-1", "delivered", updated_at="2026-12-02T15:00:03Z", channel="sms")
    assert response.json()["result"] == "stored"
    order = book(env)
    saved = sms_state(env, order)
    assert saved.sms_status == "delivered"
    with env.state.db.session() as session:
        assert session.scalar(select(WebhookEvent.applied)) is True


def test_an_event_for_an_unknown_message_changes_nothing(env: Env) -> None:
    order = book(env)
    env.message_event("someone-elses-message", "delivered")
    assert sms_state(env, order).sms_status == "queued"


def test_a_processing_failure_answers_500_and_the_event_can_be_delivered_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = env.state.call_log.apply_event
    calls = {"count": 0}

    def flaky(session: Any, data: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("database hiccup")
        original(session, data)

    monkeypatch.setattr(env.state.call_log, "apply_event", flaky)
    at = "2026-12-02T15:00:00Z"
    first = env.call_event("call.initiated", webhook_id="evt_retry", updated_at=at)
    assert first.status_code == 500
    assert first.json()["code"] == "processing_failed"
    with env.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(WebhookEvent)) == 0
    second = env.call_event("call.initiated", webhook_id="evt_retry", updated_at=at)
    assert second.json()["result"] == "processed"
    assert get_call(env) is not None


def test_the_secret_must_be_set(make_env: Callable[..., Env]) -> None:
    env = make_env(sent_dm_webhook_secret="")
    response = env.post_signed(valid_document())
    assert response.status_code == 503
    assert response.json()["code"] == "no_secret"


def test_missing_headers_are_a_bad_request(env: Env) -> None:
    response = env.client.post("/webhooks/sent", content=valid_document())
    assert response.status_code == 400
    assert response.json()["code"] == "missing_headers"


def test_a_wrong_key_is_unauthorized(env: Env) -> None:
    response = env.post_signed(valid_document(), key=b"another-key-another-key-another-key")
    assert response.status_code == 401
    assert response.json()["code"] == "bad_signature"
    assert get_call(env) is None


def test_a_tampered_body_is_unauthorized(env: Env) -> None:
    body = valid_document()
    stamp = str(int(time.time()))
    headers = {"webhook-id": "evt_1", "webhook-timestamp": stamp, "webhook-signature": sign(body, "evt_1", stamp)}
    response = env.client.post("/webhooks/sent", content=body.replace("call_1", "call_2"), headers=headers)
    assert response.status_code == 401


@pytest.mark.parametrize("offset", [-301, 301, -86400])
def test_a_stale_or_future_timestamp_is_unauthorized(env: Env, offset: int) -> None:
    response = env.post_signed(valid_document(), timestamp=str(int(time.time()) + offset))
    assert response.status_code == 401
    assert response.json()["code"] == "timestamp_out_of_range"


def test_a_timestamp_just_inside_the_window_is_accepted(env: Env) -> None:
    assert env.post_signed(valid_document(), timestamp=str(int(time.time()) - 290)).status_code == 200


@pytest.mark.parametrize("stamp", ["abc", "12.5", ""])
def test_a_timestamp_that_is_not_an_integer_is_a_bad_request(env: Env, stamp: str) -> None:
    body = valid_document()
    headers = {
        "webhook-id": "evt_1",
        "webhook-timestamp": stamp or "x",
        "webhook-signature": sign(body, "evt_1", stamp),
    }
    response = env.client.post("/webhooks/sent", content=body, headers=headers)
    assert response.status_code == 400


def test_several_signatures_in_one_header_are_accepted_when_one_matches(env: Env) -> None:
    body = valid_document()
    stamp = str(int(time.time()))
    header = f"{sign(body, 'evt_1', stamp, b'old-secret-old-secret-old-secret')} {sign(body, 'evt_1', stamp)}"
    headers = {"webhook-id": "evt_1", "webhook-timestamp": stamp, "webhook-signature": header}
    assert env.client.post("/webhooks/sent", content=body, headers=headers).status_code == 200


def test_the_older_x_webhook_headers_are_understood(env: Env) -> None:
    response = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="agent_signed_id", event_id="evt_v1_1")
    assert response.status_code == 200
    with env.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(WebhookEvent)) == 1


def test_a_replay_with_a_changed_event_id_header_is_a_duplicate(env: Env) -> None:
    """The x-webhook-event-id header is not signed, so it cannot name the event."""
    first = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="same_signed", event_id="evt_a")
    replay = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="same_signed", event_id="evt_b")
    again = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="same_signed", event_id="evt_a")
    assert [first.json()["result"], replay.json()["result"], again.json()["result"]] == [
        "processed",
        "duplicate",
        "duplicate",
    ]
    with env.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(WebhookEvent)) == 1


def test_a_captured_request_replayed_with_an_event_id_header_is_a_duplicate(env: Env) -> None:
    body = valid_document()
    stamp = str(int(time.time()))
    headers = {"x-webhook-id": "a", "x-webhook-timestamp": stamp, "x-webhook-signature": sign(body, "a", stamp)}
    assert env.client.post("/webhooks/sent", content=body, headers=headers).json()["result"] == "processed"
    replay = env.client.post("/webhooks/sent", content=body, headers={**headers, "x-webhook-event-id": "evt_new"})
    assert replay.json()["result"] == "duplicate"


def test_another_event_with_the_same_signed_id_is_processed(env: Env) -> None:
    other = json.dumps({"field": "call", "event": "call.answered", "payload": {"call_id": "call_2", "mode": "agent"}})
    first = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="same_signed", event_id="evt_a")
    second = env.post_signed(other, prefix="x-webhook-", webhook_id="same_signed", event_id="evt_b")
    assert [first.json()["result"], second.json()["result"]] == ["processed", "processed"]


def test_a_version_two_request_replayed_with_version_one_headers_is_a_duplicate(env: Env) -> None:
    first = env.post_signed(valid_document(), webhook_id="evt_both")
    replay = env.post_signed(valid_document(), prefix="x-webhook-", webhook_id="evt_both", event_id="fresh")
    assert [first.json()["result"], replay.json()["result"]] == ["processed", "duplicate"]


def test_a_body_that_is_not_json_is_rejected_after_the_signature_check(env: Env) -> None:
    response = env.post_signed("not json at all")
    assert response.status_code == 400
    assert response.json()["code"] == "bad_json"


@pytest.mark.parametrize("document", ["[1, 2]", '"text"', "{}", '{"field": 5, "payload": {}}'])
def test_a_body_without_a_string_field_is_rejected(env: Env, document: str) -> None:
    response = env.post_signed(document)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_payload"


def test_a_forged_event_never_changes_anything(env: Env) -> None:
    order = book(env)
    response = env.post_signed(
        json.dumps({"field": "message", "event": "message.delivered", "payload": {"message_id": "msg-1"}}),
        key=b"attacker-key-attacker-key-attacker",
    )
    assert response.status_code == 401
    assert sms_state(env, order).sms_status == "queued"


def test_old_stored_events_are_pruned_after_thirty_days(env: Env) -> None:
    env.call_event("call.initiated", webhook_id="evt_recent")
    with env.state.db.session() as session:
        session.add(WebhookEvent(id="evt_old", event="x", payload="{}", received_at=utcnow() - timedelta(days=31)))
        session.commit()
    assert prune(env.state) == 1
    with env.state.db.session() as session:
        assert len(list(session.scalars(select(WebhookEvent.id)))) == 1
        assert session.get(WebhookEvent, "evt_old") is None


def test_eight_deliveries_of_one_event_apply_it_once(env: Env) -> None:
    body = valid_document()
    stamp = str(int(time.time()))
    headers = {"webhook-id": "evt_race", "webhook-timestamp": stamp, "webhook-signature": sign(body, "evt_race", stamp)}
    barrier = threading.Barrier(WORKERS)

    def deliver() -> str:
        barrier.wait()
        response = handle(env.state, headers, body.encode())
        return str(json.loads(bytes(response.body))["result"])

    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda _: deliver(), range(WORKERS)))
    assert sorted(results) == ["duplicate"] * (WORKERS - 1) + ["processed"]
    assert event_names(env) == ["call.initiated"]
    with env.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(Call)) == 1


def test_a_call_event_and_a_session_that_start_together_make_one_call_row(env: Env) -> None:
    barrier = threading.Barrier(2)

    def from_session() -> None:
        barrier.wait()
        env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", datetime.now(UTC))

    def from_webhook() -> None:
        barrier.wait()
        env.call_event("call.initiated")

    with ThreadPoolExecutor(2) as pool:
        for future in [pool.submit(from_session), pool.submit(from_webhook)]:
            future.result()
    with env.state.db.session() as session:
        assert session.scalar(select(func.count()).select_from(Call)) == 1
    call = get_call(env)
    assert call is not None
    assert call.from_number == CALLER


def test_the_event_for_the_configured_agent_is_accepted(env: Env) -> None:
    assert env.call_event("call.agent_connected", agent_id=AGENT_ID).json()["result"] == "processed"
