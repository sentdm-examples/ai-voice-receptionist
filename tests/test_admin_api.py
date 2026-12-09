from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from receptionist.sentclient import NumberInfo

from .conftest import AGENT_ID, CALLER, FRONT_DESK, OTHER, Env, FakeAdmin, say
from .maintenance import GAS, report


def test_the_summary_counts_calls_work_orders_and_failed_texts(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    report(env)
    env.sms.errors.append(RuntimeError("down"))
    ticket = report(env, phone=OTHER, unit="5C", category="Lockout", safety=GAS).work_order.ticket
    env.state.work_order_sms.send(ticket)
    summary = env.client.get("/api/admin/summary").json()
    assert set(summary) == {
        "callsToday",
        "activeCalls",
        "openWorkOrders",
        "openMessages",
        "emergenciesOpen",
        "needsOffice",
        "textsFailed",
    }
    assert summary["callsToday"] == 1
    assert summary["activeCalls"] == 0
    assert summary["openWorkOrders"] == 2
    assert summary["emergenciesOpen"] == 1
    assert summary["textsFailed"] == 1


def test_the_summary_is_empty_on_a_new_line(env: Env) -> None:
    assert env.client.get("/api/admin/summary").json() == {
        "callsToday": 0,
        "activeCalls": 0,
        "openWorkOrders": 0,
        "openMessages": 0,
        "emergenciesOpen": 0,
        "needsOffice": 0,
        "textsFailed": 0,
    }


def test_the_summary_needs_a_session(make_env: Callable[..., Env]) -> None:
    env = make_env(login=False)
    response = env.client.get("/api/admin/summary")
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


def test_the_call_list_masks_numbers_and_lists_newest_first(env: Env) -> None:
    env.state.call_log.session_started("call_old", "vs_1", CALLER, None, datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    env.state.call_log.session_started("call_new", "vs_2", OTHER, None, datetime(2026, 12, 2, 12, 0, tzinfo=UTC))
    calls = env.client.get("/api/admin/calls").json()
    assert [c["id"] for c in calls] == ["call_new", "call_old"]
    assert calls[0]["caller"] == "+1 *** *** 0111"
    assert CALLER not in env.client.get("/api/admin/calls").text
    assert OTHER not in env.client.get("/api/admin/calls").text


def test_the_call_detail_shows_the_full_number_the_transcript_and_the_work_order(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    env.state.call_log.add_turn("call_1", "agent", "Thank you for calling.")
    env.state.call_log.add_turn("call_1", "caller", "My sink is clogged")
    env.state.call_log.add_turn("call_1", "tool", "report_issue() ok: Logged")
    env.state.call_log.set_outcome("call_1", "reported")
    ticket = report(env, call_id="call_1").work_order.ticket
    env.state.call_log.session_ended("call_1", "agent_hung_up", 95_000)
    detail = env.client.get("/api/admin/calls/call_1").json()
    assert detail["callerFull"] == CALLER
    assert detail["number"] == "+14155550123"
    assert [(t["speaker"], t["text"]) for t in detail["transcript"]] == [
        ("agent", "Thank you for calling."),
        ("caller", "My sink is clogged"),
        ("tool", "report_issue() ok: Logged"),
    ]
    assert detail["outcome"] == "reported"
    assert detail["status"] == "completed"
    assert detail["endReason"] == "agent_hung_up"
    assert detail["durationSeconds"] == 95
    assert detail["turns"] == 1
    assert [e["event"] for e in detail["events"]] == ["session.start", "session.end"]
    [order] = detail["workOrders"]
    assert order["ticket"] == ticket
    assert order["unit"] == "4B"
    assert order["phoneFull"] == CALLER


def test_a_call_without_work_orders_lists_none(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, None, env.clock.now())
    report(env, call_id="call_other")
    assert env.client.get("/api/admin/calls/call_1").json()["workOrders"] == []


def test_an_unknown_call_is_not_found(env: Env) -> None:
    response = env.client.get("/api/admin/calls/call_missing")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_the_call_routes_need_a_session(make_env: Callable[..., Env]) -> None:
    env = make_env(login=False)
    assert env.client.get("/api/admin/calls").status_code == 401
    assert env.client.get("/api/admin/calls/call_1").status_code == 401


def test_the_public_config_has_the_line_and_nothing_else(make_env: Callable[..., Env]) -> None:
    env = make_env(login=False)
    response = env.client.get("/api/config")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"businessName", "timezone", "sandbox", "hours", "frontDesk"}
    assert body["businessName"] == "Cedar Court Apartments"
    assert body["frontDesk"] is True
    assert body["hours"].startswith("Monday: ")
    assert FRONT_DESK not in response.text


def test_the_public_config_says_when_there_is_no_front_desk(make_env: Callable[..., Env]) -> None:
    env = make_env(login=False, front_desk_number="")
    assert env.client.get("/api/config").json()["frontDesk"] is False


def test_the_work_order_list_is_available(env: Env) -> None:
    report(env)
    [row] = env.client.get("/api/admin/work-orders").json()
    assert row["ticket"] == "WO-1001"
    assert row["phone"] == "+1 *** *** 0100"
    assert CALLER not in env.client.get("/api/admin/work-orders").text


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
        "on_call",
        "sms_sender",
        "sms_template",
        "sms_template_update",
        "sms_template_alert",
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
