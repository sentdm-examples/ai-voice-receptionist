"""Failure reasons, template choice and the gateway contract of the ticket texts."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
import sent_dm

from receptionist.models import WorkOrder
from receptionist.sentclient import SendRequest, pick_template, resolve_template

from .conftest import APPROVED, CALLER, World
from .maintenance import report, stored


def api_error(status: int, code: str) -> sent_dm.APIStatusError:
    import httpx

    request = httpx.Request("POST", "https://api.sent.dm/v3/messages")
    response = httpx.Response(status, request=request, json={"error": {"code": code, "message": "provider text"}})
    cls: Any = {400: sent_dm.BadRequestError, 401: sent_dm.AuthenticationError, 429: sent_dm.RateLimitError}.get(
        status, sent_dm.APIStatusError
    )
    return cls("failed", response=response, body={"error": {"code": code, "message": "provider text"}})  # type: ignore[no-any-return]


def test_a_provider_refusal_is_saved_with_its_code_and_a_plain_reason(world: World) -> None:
    ticket = report(world).work_order.ticket
    world.sms.errors.append(api_error(400, "DELIVERY_003"))
    outcome = world.state.work_order_sms.send(ticket)
    assert not outcome.ok
    saved = stored(world, ticket)
    assert saved.status == "open"
    assert saved.sms_status == "failed"
    assert saved.sms_reason_code == "DELIVERY_003"
    assert "10DLC" in (saved.sms_reason or "")


def test_a_rate_limit_is_saved_and_leaves_the_ticket_open(world: World) -> None:
    ticket = report(world).work_order.ticket
    world.sms.errors.append(api_error(429, "RATE_001"))
    world.state.work_order_sms.send(ticket)
    saved = stored(world, ticket)
    assert (saved.status, saved.sms_status, saved.sms_reason_code) == ("open", "failed", "RATE_001")


def test_a_network_failure_is_saved_with_a_plain_reason(world: World) -> None:
    ticket = report(world).work_order.ticket
    world.sms.errors.append(RuntimeError("boom"))
    outcome = world.state.work_order_sms.send(ticket)
    assert not outcome.ok
    assert "Something went wrong while contacting Sent" in (stored(world, ticket).sms_reason or "")
    assert "boom" not in (stored(world, ticket).sms_reason or "")


def test_a_send_that_succeeds_but_cannot_be_saved_still_counts_as_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket = report(world).work_order.ticket

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(world.state.work_order_sms, "_save", broken)
    assert world.state.work_order_sms.send(ticket).ok
    assert len(world.sms.requests) == 1


def test_a_stale_save_does_not_overwrite_a_newer_revision(world: World) -> None:
    ticket = report(world).work_order.ticket
    old: WorkOrder = stored(world, ticket)
    world.state.work_orders.update_status(ticket, "scheduled")
    world.state.work_order_sms._save(old, status="queued", template="x", message_id="old-message")
    assert stored(world, ticket).sms_message_id is None


def test_the_same_key_never_sends_two_texts(world: World) -> None:
    request = SendRequest(CALLER, "t", {}, "workorder-WO-1001-r1")
    assert world.sms.send(request) == world.sms.send(request)
    assert len(world.sms.requests) == 1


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


def test_an_unreadable_template_list_does_not_stop_the_ticket_text(world: World) -> None:
    ticket = report(world).work_order.ticket
    world.sms.status_error = RuntimeError("no list")
    assert world.state.work_order_sms.send(ticket).ok
    assert world.sms.requests[0].template == "work_order_confirmation"


def test_an_approved_custom_template_wins_over_the_default(make_world: Callable[..., World]) -> None:
    world = make_world(template_work_order="my_ticket,work_order_confirmation")
    world.sms.statuses = {**APPROVED, "my_ticket": "APPROVED"}
    ticket = report(world).work_order.ticket
    world.state.work_order_sms.send(ticket)
    assert world.sms.requests[0].template == "my_ticket"


def test_a_pending_custom_template_falls_back_to_the_default(make_world: Callable[..., World]) -> None:
    world = make_world(template_work_order="my_ticket,work_order_confirmation")
    world.sms.statuses = {**APPROVED, "my_ticket": "PENDING"}
    ticket = report(world).work_order.ticket
    world.state.work_order_sms.send(ticket)
    assert world.sms.requests[0].template == "work_order_confirmation"


def test_sandbox_mode_is_a_gateway_setting_not_a_request_field() -> None:
    assert "sandbox" not in SendRequest.__dataclass_fields__
    assert "channel" not in SendRequest.__dataclass_fields__
