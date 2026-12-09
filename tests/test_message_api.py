"""The admin routes for office messages: auth, origin check, validation, ordering, status changes and the counts."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from receptionist import api
from receptionist.auth import AdminAuth
from receptionist.main import create_app
from receptionist.models import OfficeMessage

from .conftest import CALLER, OTHER, Env

ROUTES = [
    ("get", "/api/admin/messages", None),
    ("get", "/api/admin/messages/MSG-2001", None),
    ("post", "/api/admin/messages/MSG-2001/status", {"status": "handled"}),
]
EVIL = {"origin": "https://evil.example"}


def anonymous(env: Env) -> TestClient:
    auth = AdminAuth(env.settings.admin_password, env.settings.proxy_hops, clock=time.time)
    return TestClient(create_app(env.settings, state=dataclasses.replace(env.state, auth=auth)))


def leave(env: Env, **overrides: Any) -> OfficeMessage:
    values: dict[str, Any] = {
        "phone": CALLER,
        "name": "Maria Lopez",
        "topic": "rent",
        "body": "I have a question about my rent.",
        "callback_phone": "",
        "call_id": "call_1",
    }
    values.update(overrides)
    return env.state.office_messages.create(**values)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_the_message_routes_need_a_session(env: Env, method: str, path: str, body: dict[str, str] | None) -> None:
    response = getattr(anonymous(env), method)(path, **({"json": body} if body else {}))
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


def test_an_anonymous_status_change_is_refused_before_the_body_is_read(env: Env) -> None:
    leave(env)
    assert anonymous(env).post("/api/admin/messages/MSG-2001/status").status_code == 401
    assert env.state.office_messages.get("MSG-2001").status == "open"  # type: ignore[union-attr]


def test_the_routes_are_all_behind_the_admin_router() -> None:
    paths = {route.path for route in api.admin.routes}  # type: ignore[attr-defined]
    assert {
        "/api/admin/messages",
        "/api/admin/messages/{reference}",
        "/api/admin/messages/{reference}/status",
    } <= paths


def test_the_list_is_empty_at_first(env: Env) -> None:
    assert env.client.get("/api/admin/messages").json() == []


def test_the_list_puts_open_messages_first_and_the_newest_first_in_each_group(env: Env) -> None:
    for label in ("first", "second", "third", "fourth"):
        env.clock.advance(minutes=1)
        leave(env, phone="", body=f"{label} message")
    env.state.office_messages.update_status("MSG-2003", "handled")
    listed = [(row["reference"], row["status"]) for row in env.client.get("/api/admin/messages").json()]
    assert listed == [
        ("MSG-2004", "open"),
        ("MSG-2002", "open"),
        ("MSG-2001", "open"),
        ("MSG-2003", "handled"),
    ]


def test_a_list_row_has_the_fields_the_page_shows_and_masks_the_numbers(env: Env) -> None:
    leave(env, callback_phone=OTHER, topic="complaint")
    [row] = env.client.get("/api/admin/messages").json()
    assert set(row) == {
        "reference",
        "callerName",
        "topic",
        "status",
        "open",
        "phone",
        "callbackPhone",
        "callId",
        "createdAt",
        "updatedAt",
    }
    assert row["reference"] == "MSG-2001"
    assert (row["callerName"], row["topic"], row["status"], row["open"]) == ("Maria Lopez", "complaint", "open", True)
    assert row["phone"] == "+1 *** *** 0100"
    assert row["callbackPhone"] == "+1 *** *** 0111"
    assert row["callId"] == "call_1"
    text = env.client.get("/api/admin/messages").text
    assert CALLER not in text
    assert OTHER not in text


def test_the_list_does_not_carry_the_text_of_a_message(env: Env) -> None:
    leave(env, body="A private matter about my account.")
    text = env.client.get("/api/admin/messages").text
    assert "private matter" not in text
    assert "body" not in text


def test_a_hidden_number_and_a_missing_callback_have_plain_words(env: Env) -> None:
    leave(env, phone="")
    [row] = env.client.get("/api/admin/messages").json()
    assert row["phone"] == "Hidden number"
    assert row["callbackPhone"] == "None given"


def test_the_list_stops_at_the_list_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "LIST_LIMIT", 3)
    for number in range(5):
        env.clock.advance(minutes=1)
        leave(env, phone=f"+141555501{number:02d}")
    listed = [row["reference"] for row in env.client.get("/api/admin/messages").json()]
    assert listed == ["MSG-2005", "MSG-2004", "MSG-2003"]


def test_the_list_limit_is_the_one_of_the_work_orders() -> None:
    assert api.LIST_LIMIT == 200


def test_the_detail_has_the_full_text_and_the_full_numbers(env: Env) -> None:
    leave(env, callback_phone=OTHER, body="Please call me about the December rent charge.")
    body = env.client.get("/api/admin/messages/MSG-2001").json()
    assert body["body"] == "Please call me about the December rent charge."
    assert (body["phoneFull"], body["callbackPhoneFull"]) == (CALLER, OTHER)
    assert body["phone"] == "+1 *** *** 0100"
    assert body["reference"] == "MSG-2001"


@pytest.mark.parametrize("reference", ["MSG-2001", "msg-2001", "2001"])
def test_the_detail_is_found_by_the_usual_spellings_of_the_reference(env: Env, reference: str) -> None:
    leave(env)
    assert env.client.get(f"/api/admin/messages/{reference}").json()["reference"] == "MSG-2001"


@pytest.mark.parametrize("reference", ["MSG-2002", "MSG-1", "WO-1001", "nonsense", "MSG-99999999999"])
def test_an_unknown_reference_is_not_found(env: Env, reference: str) -> None:
    leave(env)
    response = env.client.get(f"/api/admin/messages/{reference}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_a_message_is_marked_handled_and_opened_again(env: Env) -> None:
    leave(env)
    env.clock.advance(minutes=10)
    handled = env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "handled"})
    assert handled.status_code == 200
    assert handled.json()["status"] == "handled"
    assert handled.json()["open"] is False
    assert handled.json()["body"] == "I have a question about my rent."
    assert env.client.get("/api/admin/messages/MSG-2001").json()["status"] == "handled"
    reopened = env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "open"})
    assert reopened.json()["status"] == "open"
    assert reopened.json()["open"] is True


def test_a_status_change_moves_the_time_of_the_last_change_only(env: Env) -> None:
    leave(env)
    created = env.client.get("/api/admin/messages/MSG-2001").json()["createdAt"]
    env.clock.advance(minutes=10)
    changed = env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "handled"}).json()
    assert changed["createdAt"] == created
    assert changed["updatedAt"] != created


def test_a_status_change_sends_no_text(env: Env) -> None:
    leave(env)
    env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "handled"})
    env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "open"})
    assert env.sms.requests == []


def test_the_same_status_again_is_a_conflict(env: Env) -> None:
    leave(env)
    response = env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "open"})
    assert response.status_code == 409
    assert response.json()["code"] == "same_status"


def test_a_status_change_of_an_unknown_message_is_not_found(env: Env) -> None:
    response = env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "handled"})
    assert response.status_code == 404
    assert response.json()["code"] == "no_message"


@pytest.mark.parametrize(
    "body",
    [
        {"status": "resolved"},
        {"status": "in_progress"},
        {"status": ""},
        {"status": None},
        {"status": 1},
        {"state": "handled"},
        {},
    ],
)
def test_a_status_outside_the_two_is_refused_by_validation(env: Env, body: dict[str, Any]) -> None:
    leave(env)
    response = env.client.post("/api/admin/messages/MSG-2001/status", json=body)
    assert response.status_code == 400
    assert env.state.office_messages.get("MSG-2001").status == "open"  # type: ignore[union-attr]


def test_a_status_change_without_a_body_is_refused(env: Env) -> None:
    leave(env)
    assert env.client.post("/api/admin/messages/MSG-2001/status").status_code == 400


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://testserver.evil.example", "null", "http://testserver:81"]
)
def test_a_status_change_from_another_origin_is_refused_and_changes_nothing(env: Env, origin: str) -> None:
    leave(env)
    response = env.client.post(
        "/api/admin/messages/MSG-2001/status", json={"status": "handled"}, headers={"origin": origin}
    )
    assert response.status_code == 403
    assert response.json()["code"] == "cross_origin"
    assert env.state.office_messages.get("MSG-2001").status == "open"  # type: ignore[union-attr]


def test_a_status_change_from_the_same_origin_or_with_no_origin_is_allowed(env: Env) -> None:
    leave(env)
    path = "/api/admin/messages/MSG-2001/status"
    same = env.client.post(path, json={"status": "handled"}, headers={"origin": "http://testserver"})
    assert same.status_code == 200
    none = env.client.post(path, json={"status": "open"})
    assert none.status_code == 200


def test_reads_of_messages_are_not_checked_for_an_origin(env: Env) -> None:
    leave(env)
    assert env.client.get("/api/admin/messages", headers=EVIL).status_code == 200
    assert env.client.get("/api/admin/messages/MSG-2001", headers=EVIL).status_code == 200


def test_the_message_routes_answer_with_no_store(env: Env) -> None:
    leave(env)
    assert env.client.get("/api/admin/messages").headers["cache-control"] == "no-store"
    assert env.client.get("/api/admin/messages/MSG-2001").headers["cache-control"] == "no-store"


def test_the_summary_counts_the_open_messages(env: Env) -> None:
    assert env.client.get("/api/admin/summary").json()["openMessages"] == 0
    leave(env)
    leave(env, phone=OTHER)
    assert env.client.get("/api/admin/summary").json()["openMessages"] == 2
    env.client.post("/api/admin/messages/MSG-2001/status", json={"status": "handled"})
    assert env.client.get("/api/admin/summary").json()["openMessages"] == 1


def test_the_open_message_count_does_not_include_work_orders(env: Env) -> None:
    from .maintenance import report

    report(env)
    summary = env.client.get("/api/admin/summary").json()
    assert (summary["openWorkOrders"], summary["openMessages"]) == (1, 0)


def test_the_call_detail_lists_the_messages_of_that_call_only(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    leave(env, call_id="call_1")
    leave(env, call_id="call_2", body="Left on another call")
    detail = env.client.get("/api/admin/calls/call_1").json()
    assert [message["reference"] for message in detail["messages"]] == ["MSG-2001"]
    assert detail["messages"][0]["body"] == "I have a question about my rent."
    assert detail["messages"][0]["phoneFull"] == CALLER


def test_the_call_detail_lists_two_messages_of_a_call_in_the_order_they_were_left(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    leave(env, body="first")
    env.clock.advance(minutes=1)
    leave(env, body="second")
    detail = env.client.get("/api/admin/calls/call_1").json()
    assert [message["body"] for message in detail["messages"]] == ["first", "second"]


def test_a_call_without_messages_lists_none(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, None, env.clock.now())
    assert env.client.get("/api/admin/calls/call_1").json()["messages"] == []


def test_a_message_that_holds_markup_is_returned_as_plain_text(env: Env) -> None:
    hostile = "<img src=x onerror=alert(1)> & <script>"
    leave(env, body=hostile)
    assert env.client.get("/api/admin/messages/MSG-2001").json()["body"] == hostile


def test_the_message_routes_work_without_a_password_only_on_a_local_run(make_env: Callable[..., Env]) -> None:
    env = make_env(login=False, admin_password="", host="127.0.0.1")
    leave(env)
    assert env.client.get("/api/admin/messages").status_code == 200
