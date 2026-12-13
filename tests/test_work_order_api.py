"""The admin routes for work orders: auth, validation, ordering, status changes and resending a text."""

from __future__ import annotations

import csv
import dataclasses
import io
import time
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from receptionist import api
from receptionist.auth import AdminAuth
from receptionist.main import create_app
from receptionist.models import WorkOrder

from .conftest import CALLER, OTHER, Env
from .maintenance import GAS, NO, report

ROUTES = [
    ("get", "/api/admin/work-orders", None),
    ("get", "/api/admin/work-orders.csv", None),
    ("get", "/api/admin/work-orders/WO-1001", None),
    ("post", "/api/admin/work-orders/WO-1001/status", {"status": "resolved"}),
    ("post", "/api/admin/work-orders/WO-1001/resend-text", None),
]


def anonymous(env: Env) -> TestClient:
    auth = AdminAuth(env.settings.admin_password, env.settings.proxy_hops, clock=time.time)
    return TestClient(create_app(env.settings, state=dataclasses.replace(env.state, auth=auth)))


def send(env: Env, ticket: str) -> None:
    env.state.work_order_sms.send(ticket)


def force(env: Env, ticket: str, **values: object) -> None:
    order = env.state.work_orders.get(ticket)
    assert order is not None
    with env.state.db.session() as session:
        session.execute(update(WorkOrder).where(WorkOrder.id == order.id).values(**values))
        session.commit()


def csv_rows(env: Env) -> list[list[str]]:
    response = env.client.get("/api/admin/work-orders.csv")
    assert response.status_code == 200
    return list(csv.reader(io.StringIO(response.text)))


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_the_work_order_routes_need_a_session(env: Env, method: str, path: str, body: dict[str, str] | None) -> None:
    response = getattr(anonymous(env), method)(path, **({"json": body} if body else {}))
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


def test_an_anonymous_status_change_is_refused_before_the_body_is_read(env: Env) -> None:
    assert anonymous(env).post("/api/admin/work-orders/WO-1001/status").status_code == 401


def test_the_public_config_has_no_mode_and_names_the_business(env: Env) -> None:
    config = anonymous(env).get("/api/config").json()
    assert "mode" not in config
    assert config["businessName"] == "Cedar Court Apartments"


def test_the_list_is_empty_at_first(env: Env) -> None:
    assert env.client.get("/api/admin/work-orders").json() == []


def test_the_list_puts_emergencies_first_and_the_newest_first_in_each_group(env: Env) -> None:
    made = {}
    for label, category, safety in [
        ("routine old", "Pests", NO),
        ("emergency old", "Pests", GAS),
        ("urgent", "No heat", NO),
        ("routine new", "Pests", NO),
        ("emergency new", "Active flooding", NO),
    ]:
        env.clock.advance(minutes=1)
        made[label] = report(env, unit=label.replace(" ", "-"), category=category, safety=safety).work_order.ticket
    listed = [row["ticket"] for row in env.client.get("/api/admin/work-orders").json()]
    assert listed == [
        made["emergency new"],
        made["emergency old"],
        made["urgent"],
        made["routine new"],
        made["routine old"],
    ]


def test_the_list_masks_numbers_and_shows_the_columns_of_the_page(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    response = env.client.get("/api/admin/work-orders")
    assert CALLER not in response.text
    [row] = response.json()
    assert row["ticket"] == "WO-1001"
    assert (row["tenantName"], row["unit"], row["category"]) == ("Maria Lopez", "4B", "Pests")
    assert (row["urgency"], row["status"], row["open"], row["needsOffice"]) == ("routine", "open", True, False)
    assert (row["smsStatus"], row["phone"], row["callId"], row["revision"]) == (
        "queued",
        "+1 *** *** 0100",
        "call_1",
        1,
    )
    assert "description" not in row


def test_the_list_follows_the_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "LIST_LIMIT", 3)
    for index in range(5):
        report(env, unit=f"{index}A")
    assert len(env.client.get("/api/admin/work-orders").json()) == 3


def test_a_flagged_ticket_shows_its_reason_in_the_list(env: Env) -> None:
    order = report(env, safety=GAS).work_order
    env.state.work_orders.mark_needs_office(order.ticket, "The transfer to the on-call team did not connect.")
    [row] = env.client.get("/api/admin/work-orders").json()
    assert row["needsOffice"] is True
    assert row["needsOfficeReason"] == "The transfer to the on-call team did not connect."


def test_a_failed_text_shows_on_the_list_with_its_reason(env: Env) -> None:
    order = report(env).work_order
    env.sms.errors.append(RuntimeError("Sent is down"))
    send(env, order.ticket)
    [row] = env.client.get("/api/admin/work-orders").json()
    assert row["smsStatus"] == "failed"
    assert row["smsReason"]
    assert row["status"] == "open"


def test_the_csv_is_a_download_with_a_header_row(env: Env) -> None:
    response = env.client.get("/api/admin/work-orders.csv")
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="work-orders.csv"'
    assert csv_rows(env) == [
        ["ticket", "created", "urgency", "status", "category", "unit", "tenant", "description", "text status"]
    ]


def test_the_csv_has_the_same_rows_as_the_list(env: Env) -> None:
    for unit, safety in [("1A", NO), ("2A", GAS), ("3A", NO)]:
        env.clock.advance(minutes=1)
        report(env, unit=unit, safety=safety)
    listed = [row["ticket"] for row in env.client.get("/api/admin/work-orders").json()]
    assert [row[0] for row in csv_rows(env)[1:]] == listed


def test_the_csv_shows_the_columns_of_a_ticket(env: Env) -> None:
    order = report(env).work_order
    [_, row] = csv_rows(env)
    assert row[0] == "WO-1001"
    assert datetime.fromisoformat(row[1]) == order.created_at
    assert row[2:7] == ["routine", "open", "Pests", "4B", "Maria Lopez"]
    assert row[7] == order.description
    assert row[8] == order.sms_status


def test_the_csv_leaves_out_the_phone_number(env: Env) -> None:
    report(env)
    text = env.client.get("/api/admin/work-orders.csv").text
    assert CALLER not in text
    assert CALLER[-4:] not in text


@pytest.mark.parametrize("description", ["=1+1", '=HYPERLINK("http://example.com")', "+1 leak", "-2 drips", "@SUM(A1)"])
def test_a_formula_in_the_csv_comes_out_as_text(env: Env, description: str) -> None:
    order = report(env).work_order
    force(env, order.ticket, description=description)
    [_, row] = csv_rows(env)
    assert row[7] == "'" + description


def test_every_cell_of_the_csv_is_escaped(env: Env) -> None:
    order = report(env).work_order
    force(env, order.ticket, tenant_name="=cmd", unit="-4B", category="@x")
    [_, row] = csv_rows(env)
    assert (row[4], row[5], row[6]) == ("'@x", "'-4B", "'=cmd")


def test_commas_quotes_and_line_breaks_survive_the_csv(env: Env) -> None:
    order = report(env).work_order
    tricky = 'Leak, bad. She said "now"\nand then\r\nagain'
    force(env, order.ticket, description=tricky)
    [header, row] = csv_rows(env)
    assert len(row) == len(header)
    assert row[7] == tricky


def test_the_detail_shows_full_numbers_the_description_and_the_safety_answers(env: Env) -> None:
    order = report(env, callback=OTHER, safety=GAS, description="I smell gas near the stove").work_order
    send(env, order.ticket)
    detail = env.client.get("/api/admin/work-orders/WO-1001").json()
    assert detail["phoneFull"] == CALLER
    assert detail["callbackPhoneFull"] == OTHER
    assert "smsPhoneFull" not in detail
    assert [request.to for request in env.sms.requests] == [CALLER]
    assert detail["description"] == "I smell gas near the stove"
    assert detail["safetyAnswers"] == {
        "gas_smell": True,
        "carbon_monoxide_alarm": False,
        "water_near_outlets": False,
        "fire_or_smoke": False,
    }
    assert (detail["smsTemplate"], detail["smsAttempts"], detail["smsMessageId"]) == (
        "work_order_confirmation",
        1,
        "msg-1",
    )
    assert detail["urgency"] == "emergency"


def test_a_hidden_number_is_named_as_such(env: Env) -> None:
    report(env, phone="", callback=OTHER)
    [row] = env.client.get("/api/admin/work-orders").json()
    assert row["phone"] == "Hidden number"


@pytest.mark.parametrize("ticket", ["WO-9999", "nonsense", "WO-1", "0"])
def test_an_unknown_ticket_is_a_404(env: Env, ticket: str) -> None:
    response = env.client.get(f"/api/admin/work-orders/{ticket}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_a_status_change_is_saved_and_texted_through_the_update_template(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "in_progress"})
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["revision"], body["smsStatus"], body["smsTemplate"]) == (
        "in_progress",
        2,
        "queued",
        "work_order_update",
    )
    update_request = env.sms.requests[-1]
    assert update_request.template == "work_order_update"
    assert update_request.parameters["status_text"] == "A technician is working on it."
    assert update_request.idempotency_key == "workorder-WO-1001-r2"


@pytest.mark.parametrize("status", ["open", "in_progress", "scheduled", "resolved", "cancelled"])
def test_every_status_can_be_set(env: Env, status: str) -> None:
    order = report(env).work_order
    if status == "open":
        env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "resolved"})
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": status})
    assert response.status_code == 200
    assert response.json()["status"] == status


@pytest.mark.parametrize("body", [{"status": "done"}, {"status": ""}, {"status": 3}, {}, {"state": "open"}])
def test_an_unknown_status_is_a_400_and_changes_nothing(env: Env, body: dict[str, object]) -> None:
    order = report(env).work_order
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json=body)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_input"
    assert env.state.work_orders.get(order.ticket).revision == 1  # type: ignore[union-attr]


def test_a_status_change_without_a_body_is_a_400(env: Env) -> None:
    order = report(env).work_order
    assert env.client.post(f"/api/admin/work-orders/{order.ticket}/status").status_code == 400


def test_the_same_status_again_is_a_409_and_sends_no_text(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "open"})
    assert response.status_code == 409
    assert response.json()["code"] == "same_status"
    assert len(env.sms.requests) == 1


def test_a_status_change_of_an_unknown_ticket_is_a_404(env: Env) -> None:
    response = env.client.post("/api/admin/work-orders/WO-9999/status", json={"status": "resolved"})
    assert response.status_code == 404


def test_each_status_revision_is_texted_exactly_once(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    for status in ("in_progress", "scheduled", "resolved"):
        env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": status})
    env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "resolved"})
    assert [request.idempotency_key for request in env.sms.requests] == [
        "workorder-WO-1001-r1",
        "workorder-WO-1001-r2",
        "workorder-WO-1001-r3",
        "workorder-WO-1001-r4",
    ]


def test_a_status_change_for_a_ticket_without_a_valid_number_is_skipped_quietly(env: Env) -> None:
    order = report(env, phone="", callback="", safety=GAS).work_order
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "in_progress"})
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["smsStatus"], body["smsAttempts"]) == ("in_progress", "skipped", 0)
    assert env.sms.requests == []


def test_a_failed_update_text_is_saved_and_the_status_still_changes(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    env.sms.errors.append(RuntimeError("Sent is down"))
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "scheduled"})
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["smsStatus"]) == ("scheduled", "failed")
    assert body["smsReason"]


def test_a_failed_text_can_be_resent_and_is_not_sent_twice(env: Env) -> None:
    order = report(env).work_order
    env.sms.errors.append(RuntimeError("down"))
    send(env, order.ticket)
    first = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert first.status_code == 200
    assert (first.json()["smsStatus"], first.json()["smsAttempts"]) == ("queued", 2)
    second = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert second.status_code == 409
    assert second.json()["code"] == "already_sent"
    assert len(env.sms.requests) == 1


def test_a_pending_text_can_be_sent_from_the_page(env: Env) -> None:
    order = report(env).work_order
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert response.status_code == 200
    assert response.json()["smsStatus"] == "queued"


def test_a_text_that_went_out_cannot_be_resent(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert response.status_code == 409
    assert env.sms.requests[0].idempotency_key == "workorder-WO-1001-r1"
    assert len(env.sms.requests) == 1


def test_a_ticket_without_a_valid_number_cannot_be_resent(env: Env) -> None:
    order = report(env, phone="", callback="", safety=GAS).work_order
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert response.status_code == 409
    assert response.json()["code"] == "no_number"


def test_a_resend_for_an_unknown_ticket_is_a_404(env: Env) -> None:
    assert env.client.post("/api/admin/work-orders/WO-9999/resend-text").status_code == 404


def test_a_resolved_ticket_can_still_have_its_failed_text_resent(env: Env) -> None:
    order = report(env).work_order
    send(env, order.ticket)
    env.sms.errors.append(RuntimeError("down"))
    env.client.post(f"/api/admin/work-orders/{order.ticket}/status", json={"status": "resolved"})
    response = env.client.post(f"/api/admin/work-orders/{order.ticket}/resend-text")
    assert response.status_code == 200
    assert response.json()["smsStatus"] == "queued"


def test_the_summary_counts_the_work_orders(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    report(env, unit="1A")
    flood = report(env, unit="2A", category="Active flooding").work_order
    done = report(env, unit="3A").work_order
    env.state.work_orders.update_status(done.ticket, "resolved")
    env.state.work_orders.mark_needs_office(flood.ticket, "Nobody answered")
    env.sms.errors.append(RuntimeError("down"))
    send(env, flood.ticket)
    summary = env.client.get("/api/admin/summary").json()
    assert summary == {
        "callsToday": 1,
        "activeCalls": 0,
        "openWorkOrders": 2,
        "openMessages": 0,
        "emergenciesOpen": 1,
        "needsOffice": 1,
        "textsFailed": 1,
    }


def test_the_summary_of_an_empty_line_is_all_zero(env: Env) -> None:
    assert env.client.get("/api/admin/summary").json() == {
        "callsToday": 0,
        "activeCalls": 0,
        "openWorkOrders": 0,
        "openMessages": 0,
        "emergenciesOpen": 0,
        "needsOffice": 0,
        "textsFailed": 0,
    }


def test_a_call_detail_lists_the_tickets_made_on_the_call(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    report(env, call_id="call_1")
    report(env, unit="9Z", call_id="call_2")
    detail = env.client.get("/api/admin/calls/call_1").json()
    assert [order["ticket"] for order in detail["workOrders"]] == ["WO-1001"]
    assert detail["workOrders"][0]["description"] == "Ants in the kitchen"
    assert "appointments" not in detail


def test_a_call_detail_without_tickets_has_an_empty_list(env: Env) -> None:
    env.state.call_log.session_started("call_1", "vs_1", CALLER, "+14155550123", env.clock.now())
    assert env.client.get("/api/admin/calls/call_1").json()["workOrders"] == []


def test_the_list_shows_a_ticket_for_every_status(env: Env) -> None:
    for index, status in enumerate(("in_progress", "scheduled", "resolved", "cancelled")):
        order = report(env, unit=f"{index}Z").work_order
        env.state.work_orders.update_status(order.ticket, status)
    rows = env.client.get("/api/admin/work-orders").json()
    assert sorted((row["status"], row["open"]) for row in rows) == [
        ("cancelled", False),
        ("in_progress", True),
        ("resolved", False),
        ("scheduled", True),
    ]


def test_times_in_the_views_are_the_ones_of_the_clock(env: Env) -> None:
    report(env)
    [row] = env.client.get("/api/admin/work-orders").json()
    assert datetime.fromisoformat(row["createdAt"]) == datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
