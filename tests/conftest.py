from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from receptionist.config import Settings, normalize_database_url
from receptionist.conversation import CallEnded, Conversation, SpeechPort
from receptionist.llm import Completion, LLMError, Message, ToolCall, ToolSpec
from receptionist.main import build_state, create_app
from receptionist.models import Base
from receptionist.sentclient import (
    AgentInfo,
    AgentSpec,
    NumberInfo,
    SendRequest,
    SmsMarket,
    TemplateInfo,
    VoiceToken,
    WebhookInfo,
)
from receptionist.state import AppState
from receptionist.tools import CallContext

PASSWORD = "correct horse battery"
WEBHOOK_KEY = b"test-webhook-key-0123456789abcdef"
WEBHOOK_SECRET = "whsec_" + base64.b64encode(WEBHOOK_KEY).decode()
CALLER = "+14155550100"
OTHER = "+14155550111"
FRONT_DESK = "+14155550199"
ON_CALL = "+14155550188"
AGENT_ID = "agent_9f2ab000-0000-4000-8000-000000000001"
START = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
APPROVED = {
    "work_order_confirmation": "APPROVED",
    "work_order_update": "APPROVED",
    "work_order_alert": "APPROVED",
}


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeClock:
    """A clock the test moves by hand. The default is Wednesday, December 2, 2026 at 10:00 in New York."""

    def __init__(self, start: datetime = START) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, moment: datetime) -> None:
        self._now = moment

    def advance(self, **delta: float) -> None:
        self._now += timedelta(**delta)


@dataclass
class FakeSms:
    """A Sent stand-in for texts. It records every send and mimics Sent's idempotency keys."""

    requests: list[SendRequest] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)
    statuses: dict[str, str] = field(default_factory=lambda: dict(APPROVED))
    status_error: Exception | None = None
    delay: float = 0.0
    by_key: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def send(self, request: SendRequest) -> str:
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            if self.errors:
                raise self.errors.pop(0)
            cached = self.by_key.get(request.idempotency_key)
            if cached:
                return cached
            self.requests.append(request)
            message_id = f"msg-{len(self.requests)}"
            self.by_key[request.idempotency_key] = message_id
            return message_id

    def template_statuses(self) -> dict[str, str]:
        if self.status_error:
            raise self.status_error
        return self.statuses


def _maybe(value: Any) -> Any:
    if isinstance(value, Exception):
        raise value
    return value


@dataclass
class FakeAdmin:
    """A Sent stand-in for the account, voice and webhook calls."""

    account: str | Exception = "Cedar Court Apartments"
    numbers: list[NumberInfo] | Exception = field(default_factory=list)
    agents: list[AgentInfo] | Exception = field(default_factory=list)
    hooks: list[WebhookInfo] | Exception = field(default_factory=list)
    markets: list[SmsMarket] | Exception = field(default_factory=list)
    templates: list[TemplateInfo] = field(default_factory=list)
    submit_error: Exception | None = None
    voices: list[str] = field(default_factory=lambda: ["emma", "joanna"])
    token: str | Exception = "voice-token-abc"
    agent_secret: str = "whsec_" + base64.b64encode(b"fake-agent-secret-0123456789abcd").decode()
    calls: list[tuple[Any, ...]] = field(default_factory=list)

    def account_name(self) -> str:
        return str(_maybe(self.account))

    def voice_numbers(self) -> list[NumberInfo]:
        return list(_maybe(self.numbers))

    def list_agents(self) -> list[AgentInfo]:
        return list(_maybe(self.agents))

    def get_agent(self, agent_id: str) -> AgentInfo:
        for agent in self.list_agents():
            if agent.id == agent_id:
                return agent
        raise LookupError(agent_id)

    def create_agent(self, spec: AgentSpec, sandbox: bool = False) -> AgentInfo:
        self.calls.append(("create_agent", spec, sandbox))
        agent = AgentInfo(
            id=AGENT_ID,
            name=spec.name,
            session_type="text",
            tools=["hangup", "transfer"] if spec.targets else ["hangup"],
            transfer_targets=spec.targets,
            fallback=spec.on_call or spec.front_desk,
            voice=spec.voice,
            language=spec.language,
            max_call_seconds=spec.max_call_seconds,
            max_concurrent_calls=spec.max_concurrent_calls,
            websocket_url=spec.websocket_url,
            signing_secret=self.agent_secret if spec.websocket_url else None,
        )
        if not sandbox and isinstance(self.agents, list):
            self.agents.append(agent)
        return agent

    def update_agent(self, agent_id: str, spec: AgentSpec, sandbox: bool = False) -> AgentInfo:
        self.calls.append(("update_agent", agent_id, spec, sandbox))
        return self.create_agent(spec, True)

    def rotate_agent_secret(self, agent_id: str) -> str:
        self.calls.append(("rotate_agent_secret", agent_id))
        return self.agent_secret

    def delete_agent(self, agent_id: str) -> None:
        self.calls.append(("delete_agent", agent_id))

    def bind_number(self, number: str, agent_id: str) -> NumberInfo:
        self.calls.append(("bind", number, agent_id))
        return NumberInfo(number, "ACTIVE", agent_id, "agent_pending")

    def unbind_number(self, number: str) -> NumberInfo:
        self.calls.append(("unbind", number))
        return NumberInfo(number, "ACTIVE", None, "none")

    def mint_voice_token(self, identity: str, number: str, ttl: int) -> VoiceToken:
        self.calls.append(("mint_voice_token", identity, number, ttl))
        return VoiceToken(str(_maybe(self.token)), identity, number, None)

    def voice_catalogue(self) -> list[str]:
        return self.voices

    def list_webhooks(self) -> list[WebhookInfo]:
        return list(_maybe(self.hooks))

    def create_webhook(self, display_name: str, endpoint_url: str, event_types: list[str]) -> tuple[WebhookInfo, str]:
        self.calls.append(("create_webhook", display_name, endpoint_url, event_types))
        return WebhookInfo("wh_1", display_name, endpoint_url, event_types, True), WEBHOOK_SECRET

    def test_webhook(self, webhook_id: str, event_type: str) -> tuple[bool, str]:
        self.calls.append(("test_webhook", webhook_id, event_type))
        return True, "queued"

    def sms_markets(self) -> list[SmsMarket]:
        return list(_maybe(self.markets))

    def create_template(self, definition: dict[str, Any]) -> str:
        self.calls.append(("create_template", definition["name"]))
        return "PENDING"

    def find_templates(self, name: str) -> list[TemplateInfo]:
        self.calls.append(("find_templates", name))
        return [copy for copy in self.templates if copy.name == name]

    def submit_template(self, template_id: str, definition: dict[str, Any]) -> str:
        self.calls.append(("submit_template", template_id, definition["name"]))
        if self.submit_error is not None:
            raise self.submit_error
        return "PENDING"


def healthy_admin() -> FakeAdmin:
    return FakeAdmin(
        numbers=[NumberInfo("+14155550123", "ACTIVE", AGENT_ID, "agent")],
        agents=[
            AgentInfo(
                id=AGENT_ID,
                name="Cedar Court Apartments receptionist",
                session_type="text",
                tools=["hangup", "transfer"],
                transfer_targets=[FRONT_DESK, ON_CALL],
                fallback=ON_CALL,
            )
        ],
        hooks=[
            WebhookInfo(
                "wh_1", "AI voice receptionist", "https://cedar.example.com/webhooks/sent", ["call", "message"], True
            )
        ],
        markets=[SmsMarket("US", "TEN_DLC", "ACTIVE", 1)],
    )


Step = Completion | Exception | Callable[[str, Sequence[Message]], Awaitable[Completion] | Completion]


def say(text: str) -> Completion:
    return Completion(text=text)


def call(name: str, arguments: dict[str, Any] | None = None, *, text: str = "", error: str | None = None) -> Completion:
    return Completion(
        text=text,
        tool_calls=(ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name=name, arguments=arguments or {}, error=error),),
    )


def calls(*items: ToolCall, text: str = "") -> Completion:
    return Completion(text=text, tool_calls=tuple(items))


@dataclass
class Request:
    system: str
    messages: list[Message]
    tools: list[ToolSpec]


class ScriptedLLM:
    """Returns canned completions in order and records every request it received."""

    def __init__(self, *steps: Step) -> None:
        self.steps: deque[Step] = deque(steps)
        self.requests: list[Request] = []

    def push(self, *steps: Step) -> None:
        self.steps.extend(steps)

    async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
        self.requests.append(Request(system, list(messages), list(tools)))
        if not self.steps:
            raise AssertionError("The scripted model was asked for more replies than the test provided.")
        step = self.steps.popleft()
        if isinstance(step, Exception):
            raise step
        if isinstance(step, Completion):
            return step
        result = step(system, messages)
        return await result if isinstance(result, Awaitable) else result

    async def aclose(self) -> None:
        return None


def gated(gate: asyncio.Event, then: Completion) -> Step:
    async def wait(_system: str, _messages: Sequence[Message]) -> Completion:
        await gate.wait()
        return then

    return wait


class FakePort(SpeechPort):
    """A phone call the test controls. `close()` plays the part of the caller hanging up."""

    def __init__(self, *, transfer_ok: bool = True) -> None:
        self.events: list[tuple[str, ...]] = []
        self.transfer_ok = transfer_ok
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def _open(self) -> None:
        if self.closed:
            raise CallEnded

    async def say(self, text: str) -> None:
        self._open()
        self.events.append(("say", text))

    async def clear(self) -> None:
        self._open()
        self.events.append(("clear",))

    async def transfer(self, number: str) -> bool:
        self._open()
        self.events.append(("transfer", number))
        return self.transfer_ok

    async def hangup(self) -> None:
        self._open()
        self.events.append(("hangup",))

    @property
    def said(self) -> list[str]:
        return [event[1] for event in self.events if event[0] == "say"]

    def kinds(self) -> list[str]:
        return [event[0] for event in self.events]


def _reset(url: str) -> None:
    engine = create_engine(normalize_database_url(url))
    Base.metadata.drop_all(engine)
    engine.dispose()


@dataclass
class World:
    state: AppState
    settings: Settings
    clock: FakeClock
    sms: FakeSms
    admin: FakeAdmin
    llm: ScriptedLLM

    def conversation(
        self, caller: str | None = CALLER, port: FakePort | None = None, call_id: str = "call_test"
    ) -> tuple[Conversation, FakePort]:
        port = port or FakePort()
        return self.state.manager.build(CallContext(call_id=call_id, caller=caller), port), port


@dataclass
class Env(World):
    client: TestClient

    def login(self, password: str | None = None) -> None:
        response = self.client.post("/api/admin/login", json={"password": password or self.settings.admin_password})
        assert response.status_code == 200, response.text

    def post_signed(
        self,
        document: str,
        *,
        webhook_id: str | None = None,
        timestamp: str | None = None,
        key: bytes = WEBHOOK_KEY,
        prefix: str = "webhook-",
        event_id: str | None = None,
    ) -> Any:
        identifier = webhook_id or f"evt_{uuid.uuid4().hex}"
        stamp = timestamp or str(int(time.time()))
        digest = hmac.new(key, f"{identifier}.{stamp}.{document}".encode(), hashlib.sha256).digest()
        headers = {
            f"{prefix}id": identifier,
            f"{prefix}timestamp": stamp,
            f"{prefix}signature": "v1," + base64.b64encode(digest).decode(),
            "content-type": "application/json",
        }
        if prefix == "x-webhook-":
            headers["x-webhook-event-id"] = event_id or identifier
        return self.client.post("/webhooks/sent", content=document, headers=headers)

    def call_event(self, event: str, call_id: str = "call_1", **payload: Any) -> Any:
        body: dict[str, Any] = {
            "account_id": "acct_1",
            "call_id": call_id,
            "channel": "voice",
            "number": "+14155550123",
            "mode": "agent",
            "agent_id": AGENT_ID,
            "updated_at": datetime.now(UTC).isoformat(),
            **payload,
        }
        document = {"field": "call", "event": event, "timestamp": body["updated_at"], "payload": body}
        return self.post_signed(json.dumps(document), webhook_id=payload.pop("webhook_id", None))

    def message_event(self, message_id: str, status: str, **payload: Any) -> Any:
        webhook_id = payload.pop("webhook_id", None)
        body: dict[str, Any] = {"message_id": message_id, "message_status": status, **payload}
        document = {"field": "message", "event": f"message.{status}", "payload": body}
        return self.post_signed(json.dumps(document), webhook_id=webhook_id)


def make_settings(url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": url,
        "admin_password": PASSWORD,
        "sent_dm_api_key": "test-key",
        "sent_dm_webhook_secret": WEBHOOK_SECRET,
        "sent_voice_agent_id": AGENT_ID,
        "llm_api_key": "llm-test-key",
        "front_desk_number": FRONT_DESK,
        "on_call_number": ON_CALL,
        "business_name": "Cedar Court Apartments",
        "silence_seconds": 30,
        "filler_seconds": 0,
        **overrides,
    }
    return Settings(_env_file=None, **values)


@pytest.fixture
def make_world(tmp_path: Path) -> Iterator[Callable[..., World]]:
    created: list[AppState] = []
    urls: list[str] = []
    external = os.environ.get("TEST_DATABASE_URL", "")

    def build(*steps: Step, clock: FakeClock | None = None, **overrides: Any) -> World:
        url = overrides.pop("url", None) or external or f"sqlite:///{tmp_path}/receptionist-{uuid.uuid4().hex}.db"
        if external and url == external and not urls:
            _reset(url)
        urls.append(url)
        settings = make_settings(url, **overrides)
        clock = clock or FakeClock()
        sms, admin, llm = FakeSms(), healthy_admin(), ScriptedLLM(*steps)
        state = build_state(settings, gateway=sms, admin=admin, llm=llm, clock=clock)
        created.append(state)
        return World(state, settings, clock, sms, admin, llm)

    yield build
    for state in created:
        state.db.dispose()
    if external:
        _reset(external)


@pytest.fixture
def world(make_world: Callable[..., World]) -> World:
    return make_world()


@pytest.fixture
def make_env(make_world: Callable[..., World]) -> Iterator[Callable[..., Env]]:
    clients: list[TestClient] = []

    def build(*steps: Step, login: bool = True, **overrides: Any) -> Env:
        base = make_world(*steps, **overrides)
        app = create_app(base.settings, state=base.state)
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        clients.append(client)
        env = Env(base.state, base.settings, base.clock, base.sms, base.admin, base.llm, client)
        if login and base.settings.admin_password:
            env.login()
        return env

    yield build
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def env(make_env: Callable[..., Env]) -> Env:
    return make_env()


async def speak(conversation: Conversation, text: str, *, correction: bool = False, timeout: float = 5.0) -> None:
    await conversation.hear(text, correction)
    await asyncio.wait_for(conversation.wait_idle(), timeout)


async def settle(conversation: Conversation) -> None:
    await conversation.finish("test_done")


__all__ = [
    "AGENT_ID",
    "CALLER",
    "FRONT_DESK",
    "ON_CALL",
    "OTHER",
    "PASSWORD",
    "START",
    "WEBHOOK_KEY",
    "WEBHOOK_SECRET",
    "LLMError",
]
