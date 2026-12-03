from __future__ import annotations

import asyncio
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth import client_address
from .errors import ApiError, explain_exception
from .models import Appointment, Call
from .readiness import Check, _llm_check, overall, run_checks
from .schemas import (
    AppointmentDetailView,
    AppointmentView,
    CallDetailView,
    CallView,
    ConfigView,
    LoginBody,
    ReadinessView,
    ServiceView,
    SummaryView,
    WebCallView,
    appointment_detail,
    appointment_view,
    call_detail,
    call_view,
    check_view,
    status_view,
)
from .state import AppState, get_session, get_state
from .webcall import SENT_UNREACHABLE, find_web_call, mint_token

State = Annotated[AppState, Depends(get_state)]
DbSession = Annotated[Session, Depends(get_session)]

LLM_CACHE_SECONDS = 5 * 60
LIST_LIMIT = 200
RETRYABLE_TEXT = frozenset({"failed", "blocked", "filtered", "cancelled", "pending"})

public = APIRouter(prefix="/api")
session_router = APIRouter(prefix="/api/admin")


def require_admin(request: Request, state: State) -> None:
    state.auth.require(request)


admin = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


@public.get("/config")
def get_config(state: State) -> ConfigView:
    settings = state.settings
    return ConfigView(
        business_name=settings.business_name,
        timezone=settings.business_timezone,
        sandbox=settings.sent_sandbox,
        hours=state.schedule.hours_summary(),
        services=[ServiceView(name=s.name, minutes=s.minutes) for s in state.schedule.services],
        front_desk=bool(settings.front_desk_number),
    )


@session_router.get("/session")
def get_session_state(request: Request, state: State) -> dict[str, bool]:
    return {"required": state.auth.required, "signedIn": state.auth.signed_in(request)}


@session_router.post("/login")
def login(body: LoginBody, request: Request, response: Response, state: State) -> dict[str, bool]:
    state.auth.login(request, response, body.password)
    return {"ok": True}


@session_router.post("/logout")
def logout(request: Request, response: Response, state: State) -> dict[str, bool]:
    state.auth.logout(request, response)
    return {"ok": True}


@admin.get("/summary")
def get_summary(state: State, session: DbSession) -> SummaryView:
    active = state.active_calls()  # first, because SQLite lets one session hold the write lock at a time
    now = state.clock.now()
    local = state.schedule.local(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    calls_today = session.scalar(select(func.count()).select_from(Call).where(Call.started_at >= midnight)) or 0
    upcoming = (
        session.scalar(
            select(func.count())
            .select_from(Appointment)
            .where(Appointment.status == "booked", Appointment.ends_at > now)
        )
        or 0
    )
    failed = (
        session.scalar(
            select(func.count())
            .select_from(Appointment)
            .where(
                Appointment.status == "booked",
                Appointment.ends_at > now,
                Appointment.sms_status.in_(["failed", "blocked", "filtered"]),
            )
        )
        or 0
    )
    return SummaryView(
        calls_today=calls_today,
        active_calls=active,
        upcoming_appointments=upcoming,
        texts_failed=failed,
    )


async def _cached_llm_check(state: AppState, refresh: bool) -> Check:
    cache = state.llm_cache
    if not refresh and cache.check is not None and time.monotonic() - cache.at < LLM_CACHE_SECONDS:
        return cache.check
    check = await _llm_check(state.settings, state.llm)
    cache.check, cache.at = check, time.monotonic()
    return check


@admin.get("/readiness")
async def get_readiness(state: State, refresh: bool = False) -> ReadinessView:
    checks = await run_checks(
        state.settings,
        state.admin,
        state.gateway,
        state.llm,
        llm_check=lambda: _cached_llm_check(state, refresh),
    )
    return ReadinessView(
        status=overall(checks),
        checks=[check_view(check) for check in checks],
        agent=status_view(state.status),
        active_calls=await asyncio.to_thread(state.active_calls),
        checked_at=state.clock.now(),
    )


@admin.get("/web-call")
def get_web_call(state: State) -> WebCallView:
    found = find_web_call(state.settings, state.admin)
    return WebCallView(available=found.available, number=found.number, code=found.code, reason=found.reason)


@admin.post("/web-call/token")
def create_web_call_token(request: Request, state: State) -> PlainTextResponse:
    if not state.web_call_limiter.allow(client_address(request, state.settings.proxy_hops)):
        raise ApiError(429, "Too many call attempts. Wait a minute and try again.", "rate_limited")
    found = find_web_call(state.settings, state.admin)
    if not found.available or found.number is None:
        raise ApiError(409, found.reason or "A browser call is not available.", found.code or "unavailable")
    try:
        minted = mint_token(state.admin, found.number)
    except Exception as exc:
        raise ApiError(502, explain_exception(exc).text(), SENT_UNREACHABLE) from exc
    return PlainTextResponse(minted.token)


@admin.get("/calls")
def list_calls(state: State) -> list[CallView]:
    return [call_view(call) for call in state.call_log.list_calls(LIST_LIMIT)]


@admin.get("/calls/{call_id}")
def get_call(call_id: str, state: State, session: DbSession) -> CallDetailView:
    found = state.call_log.detail(call_id)
    if found is None:
        raise ApiError(404, "That call was not found.", "not_found")
    call, turns, events = found
    booked = list(
        session.scalars(select(Appointment).where(Appointment.call_id == call_id).order_by(Appointment.created_at))
    )
    return call_detail(call, turns, events, booked, state.schedule, state.clock.now())


@admin.get("/appointments")
def list_appointments(state: State, session: DbSession) -> list[AppointmentView]:
    state.appointments.sweep()
    now = state.clock.now()
    rows = session.scalars(select(Appointment).order_by(Appointment.starts_at.desc()).limit(LIST_LIMIT))
    return [appointment_view(row, state.schedule, now) for row in rows]


@admin.get("/appointments/{appointment_id}")
def get_appointment(appointment_id: str, state: State, session: DbSession) -> AppointmentDetailView:
    row = session.get(Appointment, appointment_id)
    if row is None:
        raise ApiError(404, "That appointment was not found.", "not_found")
    return appointment_detail(row, state.schedule, state.clock.now())


@admin.post("/appointments/{appointment_id}/resend-text")
def resend_text(appointment_id: str, state: State) -> AppointmentDetailView:
    row = state.appointments.get(appointment_id)
    if row is None:
        raise ApiError(404, "That appointment was not found.", "not_found")
    if row.status != "booked" or row.ends_at <= state.clock.now():
        raise ApiError(409, "Only an upcoming appointment can get a text.", "not_upcoming")
    if row.sms_status not in RETRYABLE_TEXT:
        raise ApiError(409, "The text for this appointment was already sent.", "already_sent")
    state.sms.send(row.id)
    fresh = state.appointments.get(appointment_id)
    assert fresh is not None
    return appointment_detail(fresh, state.schedule, state.clock.now())


__all__ = ["admin", "public", "session_router"]
