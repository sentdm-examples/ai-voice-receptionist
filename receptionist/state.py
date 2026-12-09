from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta

from fastapi import Request
from sqlalchemy.orm import Session

from .auth import AdminAuth
from .calllog import CallLog
from .calls import CallManager
from .clock import Clock
from .config import Settings
from .db import Database
from .handshake import ReplayGuard
from .llm import LLM
from .office_messages import OfficeMessageService
from .ratelimit import RateLimiter
from .readiness import Check
from .schedule import Schedule
from .sentclient import SentAdmin, SmsGateway
from .sms import WorkOrderSms
from .tools import ToolBox
from .voice import AgentStatus
from .workorders import WorkOrderService

WEB_CALL_TOKENS_PER_MINUTE = 10
ACTIVE_GRACE_SECONDS = 120


@dataclass
class LlmCache:
    check: Check | None = None
    at: float = 0.0


@dataclass
class AppState:
    settings: Settings
    db: Database
    schedule: Schedule
    clock: Clock
    gateway: SmsGateway
    admin: SentAdmin
    llm: LLM
    work_orders: WorkOrderService
    work_order_sms: WorkOrderSms
    office_messages: OfficeMessageService
    call_log: CallLog
    toolbox: ToolBox
    manager: CallManager
    auth: AdminAuth
    status: AgentStatus
    llm_cache: LlmCache = field(default_factory=LlmCache)
    web_call_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(WEB_CALL_TOKENS_PER_MINUTE, 60))
    handshakes: ReplayGuard = field(default_factory=ReplayGuard)

    def active_calls(self) -> int:
        """Calls that are live now. A serverless app cannot count its own calls, so it asks the call log."""
        if not self.settings.serving:
            return self.manager.active
        since = self.clock.now() - timedelta(seconds=self.settings.call_limit_seconds + ACTIVE_GRACE_SECONDS)
        return self.call_log.count_active(since)


def get_state(request: Request) -> AppState:
    state: AppState = request.app.state.services
    return state


def get_session(request: Request) -> Iterator[Session]:
    with get_state(request).db.session() as session:
        yield session
