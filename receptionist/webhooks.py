from __future__ import annotations

import json
import logging
import time
from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from .calllog import call_event_from_document
from .messages import apply_message_event, event_from_payload, replay_unapplied
from .models import WebhookEvent, utcnow
from .state import AppState, get_state
from .verify import HeaderError, check_timestamp, matching_signature, read_headers

log = logging.getLogger("receptionist")

RETENTION = timedelta(days=30)

router = APIRouter()


def _reply(result: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"ok": True, "result": result}, status_code=status)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=status)


def prune(state: AppState) -> int:
    with state.db.session() as session:
        result = session.execute(delete(WebhookEvent).where(WebhookEvent.received_at < utcnow() - RETENTION))
        session.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]


def _is_ours(state: AppState, agent_id: str | None) -> bool:
    configured = state.settings.sent_voice_agent_id
    return not (configured and agent_id and agent_id != configured)


def handle(state: AppState, headers: dict[str, str], raw: bytes) -> JSONResponse:
    secret = state.settings.sent_dm_webhook_secret
    if not secret:
        return _error(503, "no_secret", "The webhook secret is not set on this server.")
    try:
        delivery = read_headers(headers)
        check_timestamp(delivery.timestamp, time.time())
    except HeaderError as error:
        return _error(error.status, error.code, error.message)
    if matching_signature(secret, delivery, raw) is None:
        return _error(401, "bad_signature", "The webhook signature is not valid.")

    try:
        document = json.loads(raw)
    except ValueError:
        return _error(400, "bad_json", "The webhook body is not valid JSON.")
    if not isinstance(document, dict) or not isinstance(document.get("field"), str):
        return _error(400, "invalid_payload", "The body must be a JSON object with a string field.")

    now = utcnow()
    kind = document["field"]
    call = call_event_from_document(document, now) if kind == "call" else None
    text = event_from_payload(document, now) if kind == "message" else None
    payload = document.get("payload")
    message_id = payload.get("message_id") if isinstance(payload, dict) else None
    if call is not None:
        if not _is_ours(state, call.agent_id):
            return _reply("ignored")
        ref = call.call_id
    elif text is not None and isinstance(message_id, str) and message_id:
        ref = message_id
    else:
        return _reply("ignored")

    try:
        with state.db.session() as session:
            stored = WebhookEvent(
                id=delivery.dedupe_key(raw),
                event=str(document.get("event") or "")[:60],
                ref=ref,
                payload=raw.decode("utf-8", "replace"),
            )
            session.add(stored)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                return _reply("duplicate")
            result = "processed"
            if call is not None:
                state.call_log.apply_event(session, call)
                stored.applied = True
            elif text is not None:
                if apply_message_event(session, ref, text) == "unknown_message":
                    result = "stored"
                else:
                    stored.applied = True
            session.commit()
            return _reply(result)
    except Exception:
        log.exception("Could not process webhook event %s.", delivery.signed_id)
        return _error(500, "processing_failed", "The event could not be processed. Try again.")


@router.post("/webhooks/sent")
async def receive(request: Request) -> JSONResponse:
    raw = await request.body()
    headers = {name.lower(): value for name, value in request.headers.items()}
    return await run_in_threadpool(handle, get_state(request), headers, raw)


__all__ = ["handle", "prune", "replay_unapplied", "router"]
