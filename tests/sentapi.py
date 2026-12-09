"""Answers shaped like the Sent API, for the stand-in server."""

from __future__ import annotations

from typing import Any

from .standin import Reply, StandIn

AGENT_ID = "agent_9f2ab000-0000-4000-8000-000000000001"
NUMBER = "+14155550123"
FRONT_DESK = "+14155550199"
ON_CALL = "+14155550188"


def ok(data: Any, status: int = 200) -> Reply:
    return Reply(
        status, {"success": True, "data": data, "error": None, "meta": {"request_id": "req_test", "version": "v3"}}
    )


def failure(status: int, code: str, message: str, details: dict[str, list[str]] | None = None) -> Reply:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return Reply(status, {"success": False, "status": status, "error": error})


def agent(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": AGENT_ID,
        "name": "Cedar Court Apartments receptionist",
        "session_type": "text",
        "websocket_url": None,
        "speech": {"setting": "standard", "voice": "emma", "language": "en-US"},
        "audio": None,
        "greeting": None,
        "tools": ["transfer", "hangup"],
        "transfer_targets": [{"kind": "number", "value": FRONT_DESK}, {"kind": "number", "value": ON_CALL}],
        "fallback": {"kind": "number", "value": ON_CALL},
        "limits": {"max_call_seconds": 600, "max_concurrent_calls": 5, "allowed_countries": None},
        "transcripts": {"store": False, "retention_days": 30},
        "created_at": "2026-12-02T12:00:00Z",
        "updated_at": None,
    }
    body.update(overrides)
    return body


def number(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "number": NUMBER,
        "status": "ACTIVE",
        "default_for_app_calls": True,
        "callback_url": None,
        "agent_id": AGENT_ID,
        "routes_to": "agent",
        "created_at": "2026-12-02T12:00:00Z",
        "updated_at": None,
    }
    body.update(overrides)
    return body


def webhook(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "wh_1",
        "display_name": "AI voice receptionist",
        "endpoint_url": "https://cedar.example.com/webhooks/sent",
        "event_types": ["call", "message"],
        "is_active": True,
    }
    body.update(overrides)
    return body


def page(key: str, items: list[Any], has_more: bool = False) -> Reply:
    return ok({key: items, "pagination": {"has_more": has_more, "page": 1, "page_size": 100}})


def healthy(server: StandIn) -> None:
    """Routes for an account that is ready for calls."""
    server.on("GET", "/v3/me", ok({"id": "acct_1", "name": "Cedar Court Apartments"}))
    server.on("GET", "/v3/channels/voice", ok([number()]))
    server.on("GET", "/v3/voice/agents", page("agents", [agent()]))
    server.on("GET", "/v3/webhooks", page("webhooks", [webhook()]))
    server.on(
        "GET",
        "/v3/channels",
        ok(
            {
                "sms": [
                    {"country": "US", "number_type": "TEN_DLC", "status": "ACTIVE", "numbers": [{"status": "ACTIVE"}]}
                ]
            }
        ),
    )
    server.on(
        "GET",
        "/v3/templates",
        page(
            "templates",
            [
                {"name": "work_order_confirmation", "status": "APPROVED"},
                {"name": "work_order_update", "status": "APPROVED"},
                {"name": "work_order_alert", "status": "APPROVED"},
            ],
        ),
    )
    server.on(
        "GET",
        "/v3/voice/voices",
        ok({"voices": [{"name": "emma", "language": "en-US", "default": True}], "languages": ["en-US"]}),
    )
