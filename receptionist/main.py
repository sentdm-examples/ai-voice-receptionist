from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import api, voice_server, webhooks
from .auth import AdminAuth
from .breaker import BreakerLLM
from .calllog import CallLog
from .calls import CallManager
from .clock import Clock, SystemClock
from .config import Settings, load_settings
from .db import Database
from .errors import ApiError
from .llm import LLM
from .middleware import HardeningMiddleware
from .office_messages import OfficeMessageService
from .providers import create_llm
from .sentclient import SentAdmin, SentClient, SmsGateway
from .sms import WorkOrderSms
from .state import AppState
from .tools import ToolBox
from .voice import AgentStatus, serve_status
from .workorders import WorkOrderService

log = logging.getLogger("receptionist")

STATIC_DIR = Path(__file__).parent / "static"
SERVICE_WORKER = STATIC_DIR / "vendor" / "sent-voice-client" / "sw.js"
PRUNE_SECONDS = 60 * 60


def _page(name: str) -> FileResponse:
    path = STATIC_DIR / name
    if not path.is_file():
        raise ApiError(404, "That page is not available.", "not_found")
    return FileResponse(path)


def _error(status: int, message: str, code: str | None = None) -> JSONResponse:
    body = {"error": message, **({"code": code} if code else {})}
    return JSONResponse(body, status_code=status)


def build_state(
    settings: Settings,
    *,
    gateway: SmsGateway | None = None,
    admin: SentAdmin | None = None,
    llm: LLM | None = None,
    clock: Clock | None = None,
    status: AgentStatus | None = None,
) -> AppState:
    clock = clock or SystemClock()
    db = Database(settings.resolved_database_url, serverless=settings.serving)
    schedule = settings.build_schedule()
    sent = SentClient(settings.sent_dm_api_key, settings.sent_sandbox, settings.sent_base_url)
    gateway = gateway or sent
    admin = admin or sent
    llm = llm or BreakerLLM(
        create_llm(settings),
        failure_threshold=settings.llm_breaker_threshold,
        cooldown_seconds=settings.llm_breaker_cooldown_seconds,
    )
    work_orders = WorkOrderService(
        db,
        schedule,
        clock,
        timedelta(minutes=settings.duplicate_window_minutes),
        settings.max_tickets_per_number_per_hour,
    )
    work_order_sms = WorkOrderSms(
        db,
        gateway,
        work_orders,
        business_name=settings.business_name,
        confirmation_templates=settings.work_order_candidates(),
        update_templates=settings.work_order_update_candidates(),
        alert_templates=settings.work_order_alert_candidates(),
        on_call=settings.on_call_number or None,
    )
    office_messages = OfficeMessageService(db, clock, settings.max_messages_per_number_per_hour)
    call_log = CallLog(db, clock)
    toolbox = ToolBox(
        schedule=schedule,
        clock=clock,
        front_desk=settings.front_desk_number or None,
        default_country=settings.default_country_code,
        work_orders=work_orders,
        work_order_sms=work_order_sms,
        office_messages=office_messages,
        rules=settings.triage_rules,
        on_call=settings.on_call_number or None,
    )
    manager = CallManager(
        settings=settings, schedule=schedule, toolbox=toolbox, llm=llm, call_log=call_log, clock=clock
    )
    return AppState(
        settings=settings,
        db=db,
        schedule=schedule,
        clock=clock,
        gateway=gateway,
        admin=admin,
        llm=llm,
        work_orders=work_orders,
        work_order_sms=work_order_sms,
        office_messages=office_messages,
        call_log=call_log,
        toolbox=toolbox,
        manager=manager,
        auth=AdminAuth(settings.admin_password, settings.proxy_hops),
        status=status or (serve_status(settings) if settings.serving else AgentStatus()),
    )


def _prune_calls(state: AppState) -> int:
    days = state.settings.call_retention_days
    if days <= 0:
        return 0
    return state.call_log.prune(state.clock.now() - timedelta(days=days))


def _prune_all(state: AppState) -> None:
    """One pass of every prune. Each runs on its own, so a failing webhook prune does not keep old calls around."""
    try:
        webhooks.prune(state)
    except Exception:
        log.warning("Could not prune old webhook events.", exc_info=True)
    try:
        _prune_calls(state)
    except Exception:
        log.warning("Could not prune old calls.", exc_info=True)


async def _prune_once(state: AppState) -> None:
    """Runs one prune in a thread. Cancelling the task cannot stop a thread, so a cancel waits for the thread to end
    before it goes on, and the database is never disposed under a running statement."""
    work = asyncio.ensure_future(asyncio.to_thread(_prune_all, state))
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await work
        raise


async def _prune_forever(state: AppState, *, repeat: bool = True) -> None:
    """Deletes old webhook events and, when CALL_RETENTION_DAYS is set, old calls. A serverless instance lives too
    briefly to sleep, so it prunes once."""
    while True:
        try:
            await _prune_once(state)
        except Exception:
            log.warning("Could not prune.", exc_info=True)
        if not repeat:
            return
        await asyncio.sleep(PRUNE_SECONDS)


def create_app(
    settings: Settings | None = None,
    *,
    gateway: SmsGateway | None = None,
    admin: SentAdmin | None = None,
    llm: LLM | None = None,
    clock: Clock | None = None,
    status: AgentStatus | None = None,
    state: AppState | None = None,
) -> FastAPI:
    settings = settings or (state.settings if state else load_settings())
    state = state or build_state(settings, gateway=gateway, admin=admin, llm=llm, clock=clock, status=status)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        for warning in settings.startup_warnings():
            print(f"Warning: {warning}", file=sys.stderr, flush=True)
        pruner = asyncio.create_task(_prune_forever(state, repeat=not settings.serving))
        yield
        pruner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pruner
        await state.manager.shutdown()
        await state.llm.aclose()
        state.db.dispose()

    app = FastAPI(title="AI voice receptionist", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = state
    app.add_middleware(HardeningMiddleware, proxy_hops=settings.proxy_hops)

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.message, exc.code)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 413:
            return _error(413, "The request is too large.", "too_large")
        message = (
            exc.detail if isinstance(exc.detail, str) and exc.status_code != 404 else HTTPStatus(exc.status_code).phrase
        )
        return _error(exc.status_code, "Not found." if exc.status_code == 404 else message)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return _error(400, "The request is not valid. Check the fields and try again.", "invalid_input")

    @app.exception_handler(Exception)
    async def unexpected(_request: Request, exc: Exception) -> JSONResponse:
        log.error("Unhandled error", exc_info=exc)
        return _error(500, "Something went wrong on the server. Try again.", "server_error")

    app.include_router(api.public)
    app.include_router(api.session_router)
    app.include_router(api.admin)
    app.include_router(webhooks.router)
    if settings.serving:
        app.include_router(voice_server.router)

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return _page("index.html")

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return _page("login.html")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        """The SDK looks for its service worker at the site root, which is how a call from the browser can ring."""
        return FileResponse(SERVICE_WORKER, media_type="text/javascript")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def __getattr__(name: str) -> FastAPI:
    if name == "app":
        created = create_app()
        globals()["app"] = created
        return created
    raise AttributeError(name)
