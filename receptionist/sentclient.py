"""The only module that imports the Sent SDK. Everything else talks to the Protocols below."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import sent_dm

from .errors import AcceptedWithoutId, MissingApiKeyError

log = logging.getLogger("receptionist")

TEMPLATE_CACHE_SECONDS = 5 * 60
REQUEST_TIMEOUT_SECONDS = 10.0
MAX_RETRIES = 1
MAX_TEMPLATES = 2000
PAGE_SIZE = 100


@dataclass(frozen=True)
class SendRequest:
    to: str
    template: str
    parameters: dict[str, str]
    idempotency_key: str


@dataclass(frozen=True)
class AgentSpec:
    name: str
    voice: str
    language: str
    max_call_seconds: int
    max_concurrent_calls: int
    front_desk: str | None = None
    websocket_url: str | None = None
    dial_in: bool = False
    on_call: str | None = None
    scheduled_on_call: tuple[str, ...] = ()

    @property
    def targets(self) -> list[str]:
        """The numbers the agent may transfer to: the front desk and every on-call number of the tenant line."""
        return list(
            dict.fromkeys(number for number in (self.front_desk, self.on_call, *self.scheduled_on_call) if number)
        )


@dataclass(frozen=True)
class AgentInfo:
    id: str
    name: str
    session_type: str
    tools: list[str] = field(default_factory=list)
    transfer_targets: list[str] = field(default_factory=list)
    fallback: str | None = None
    websocket_url: str | None = None
    voice: str | None = None
    language: str | None = None
    max_call_seconds: int | None = None
    max_concurrent_calls: int | None = None
    signing_secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NumberInfo:
    number: str
    status: str
    agent_id: str | None
    routes_to: str | None
    callback_url: str | None = None


@dataclass(frozen=True)
class VoiceToken:
    token: str
    identity: str
    number: str
    expires_at: datetime | None


@dataclass(frozen=True)
class WebhookInfo:
    id: str
    display_name: str
    endpoint_url: str
    event_types: list[str]
    is_active: bool


@dataclass(frozen=True)
class SmsMarket:
    country: str
    number_type: str
    status: str
    active_numbers: int


@dataclass(frozen=True)
class TemplateInfo:
    id: str
    name: str
    status: str
    created_at: float = 0.0


class SmsGateway(Protocol):
    def send(self, request: SendRequest) -> str: ...

    def template_statuses(self) -> dict[str, str]: ...


class SentAdmin(Protocol):
    def account_name(self) -> str: ...

    def voice_numbers(self) -> list[NumberInfo]: ...

    def list_agents(self) -> list[AgentInfo]: ...

    def get_agent(self, agent_id: str) -> AgentInfo: ...

    def create_agent(self, spec: AgentSpec, sandbox: bool = False) -> AgentInfo: ...

    def update_agent(self, agent_id: str, spec: AgentSpec, sandbox: bool = False) -> AgentInfo: ...

    def rotate_agent_secret(self, agent_id: str) -> str: ...

    def delete_agent(self, agent_id: str) -> None: ...

    def bind_number(self, number: str, agent_id: str) -> NumberInfo: ...

    def unbind_number(self, number: str) -> NumberInfo: ...

    def mint_voice_token(self, identity: str, number: str, ttl: int) -> VoiceToken: ...

    def voice_catalogue(self) -> list[str]: ...

    def list_webhooks(self) -> list[WebhookInfo]: ...

    def create_webhook(
        self, display_name: str, endpoint_url: str, event_types: list[str]
    ) -> tuple[WebhookInfo, str]: ...

    def test_webhook(self, webhook_id: str, event_type: str) -> tuple[bool, str]: ...

    def sms_markets(self) -> list[SmsMarket]: ...

    def create_template(self, definition: dict[str, Any]) -> str: ...

    def find_templates(self, name: str) -> list[TemplateInfo]: ...

    def submit_template(self, template_id: str, definition: dict[str, Any]) -> str: ...


def pick_template(candidates: Sequence[str], statuses: dict[str, str] | None) -> str:
    if statuses is None:
        return candidates[-1]
    for name in candidates:
        if statuses.get(name) == "APPROVED":
            return name
    return candidates[-1]


def resolve_template(gateway: SmsGateway, candidates: Sequence[str]) -> str:
    if len(candidates) == 1:
        return candidates[0]
    try:
        statuses: dict[str, str] | None = gateway.template_statuses()
    except Exception:
        log.warning("Could not read template statuses from Sent. Using the last name in the list.", exc_info=True)
        statuses = None
    return pick_template(candidates, statuses)


def _agent_info(agent: Any) -> AgentInfo:
    targets = [party.value for party in agent.transfer_targets or [] if party.kind == "number" and party.value]
    limits = agent.limits
    speech = agent.speech
    return AgentInfo(
        id=agent.id or "",
        name=agent.name or "",
        session_type=agent.session_type or "",
        tools=list(agent.tools or []),
        transfer_targets=targets,
        fallback=agent.fallback.value if agent.fallback else None,
        websocket_url=agent.websocket_url,
        voice=speech.voice if speech else None,
        language=speech.language if speech else None,
        max_call_seconds=limits.max_call_seconds if limits else None,
        max_concurrent_calls=limits.max_concurrent_calls if limits else None,
        signing_secret=agent.signing_secret,
    )


def _number_info(number: Any) -> NumberInfo:
    return NumberInfo(
        number=number.number or "",
        status=number.status or "",
        agent_id=number.agent_id,
        routes_to=number.routes_to,
        callback_url=number.callback_url,
    )


def _webhook_info(hook: Any) -> WebhookInfo:
    return WebhookInfo(
        id=hook.id or "",
        display_name=hook.display_name or "",
        endpoint_url=hook.endpoint_url or "",
        event_types=list(hook.event_types or []),
        is_active=bool(hook.is_active),
    )


def agent_body(spec: AgentSpec) -> dict[str, Any]:
    """The fields of the agent record, as the Sent API documents them for a text agent that Sent speaks for."""
    body: dict[str, Any] = {
        "name": spec.name,
        "session_type": "text",
        "speech": {"setting": "standard", "voice": spec.voice, "language": spec.language},
        "tools": ["hangup", "transfer"] if spec.targets else ["hangup"],
        "limits": {"max_call_seconds": spec.max_call_seconds, "max_concurrent_calls": spec.max_concurrent_calls},
    }
    if spec.targets:
        body["transfer_targets"] = [{"kind": "number", "value": number} for number in spec.targets]
        fallback = spec.on_call or (spec.scheduled_on_call[0] if spec.scheduled_on_call else None)
        body["fallback"] = {"kind": "number", "value": fallback or spec.targets[0]}
    if spec.websocket_url:
        body["websocket_url"] = spec.websocket_url
    return body


class SentClient:
    def __init__(
        self,
        api_key: str,
        sandbox: bool = False,
        base_url: str = "",
        client: sent_dm.Sent | None = None,
    ) -> None:
        self._api_key = api_key
        self._sandbox = sandbox
        self._base_url = base_url
        self._client = client
        self._lock = threading.Lock()
        self._templates: dict[str, str] = {}
        self._templates_at = 0.0

    def _sdk(self) -> sent_dm.Sent:
        if self._client is None:
            if not self._api_key:
                raise MissingApiKeyError
            self._client = sent_dm.Sent(
                api_key=self._api_key,
                base_url=self._base_url or None,
                timeout=REQUEST_TIMEOUT_SECONDS,
                max_retries=MAX_RETRIES,
            )
        return self._client

    def send(self, request: SendRequest) -> str:
        response = self._sdk().messages.send(
            to=[request.to],
            template={"name": request.template, "parameters": request.parameters},
            sandbox=self._sandbox,
            idempotency_key=request.idempotency_key,
        )
        recipients = response.data.recipients if response.data else None
        message_id = recipients[0].message_id if recipients else None
        if not message_id:
            raise AcceptedWithoutId("Sent accepted the request without a message id.")
        return message_id

    def template_statuses(self) -> dict[str, str]:
        with self._lock:
            if self._templates and time.monotonic() - self._templates_at < TEMPLATE_CACHE_SECONDS:
                return self._templates
        fresh: dict[str, str] = {}
        for index, template in enumerate(self._sdk().templates.list(page_size=PAGE_SIZE)):
            if index >= MAX_TEMPLATES:
                break
            if template.name:
                fresh[template.name] = template.status or ""
        with self._lock:
            self._templates = fresh
            self._templates_at = time.monotonic()
        return fresh

    def create_template(self, definition: dict[str, Any]) -> str:
        response = self._sdk().templates.create(**definition)
        return (response.data.status if response.data else None) or "unknown"

    def find_templates(self, name: str) -> list[TemplateInfo]:
        found: list[TemplateInfo] = []
        for index, template in enumerate(self._sdk().templates.list(page_size=PAGE_SIZE, search=name)):
            if index >= MAX_TEMPLATES:
                break
            if template.name == name and template.id:
                created = template.created_at.timestamp() if template.created_at else 0.0
                found.append(TemplateInfo(template.id, name, template.status or "", created))
        return found

    def submit_template(self, template_id: str, definition: dict[str, Any]) -> str:
        response = self._sdk().templates.update(
            template_id,
            name=definition["name"],
            category=definition["category"],
            language=definition["language"],
            definition=definition["definition"],
            submit_for_review=True,
        )
        with self._lock:
            self._templates = {}
        return (response.data.status if response.data else None) or "unknown"

    def account_name(self) -> str:
        data = self._sdk().me.retrieve().data
        return (data.name if data else None) or "your account"

    def voice_numbers(self) -> list[NumberInfo]:
        data = self._sdk().channels.voice.list().data or []
        return [_number_info(number) for number in data]

    def list_agents(self) -> list[AgentInfo]:
        return [_agent_info(agent) for agent in self._sdk().voice.agents.list(page_size=PAGE_SIZE)]

    def get_agent(self, agent_id: str) -> AgentInfo:
        data = self._sdk().voice.agents.retrieve(agent_id).data
        if data is None:
            raise RuntimeError("Sent returned no agent.")
        return _agent_info(data)

    def create_agent(self, spec: AgentSpec, sandbox: bool = False) -> AgentInfo:
        response = self._sdk().voice.agents.create(sandbox=sandbox or sent_dm.omit, **agent_body(spec))
        if response.data is None:
            raise RuntimeError("Sent returned no agent.")
        return _agent_info(response.data)

    def update_agent(self, agent_id: str, spec: AgentSpec, sandbox: bool = False) -> AgentInfo:
        body = agent_body(spec)
        body.pop("session_type")
        if not spec.targets:
            body["transfer_targets"] = None
            body["fallback"] = None
        if spec.dial_in:
            body["websocket_url"] = None
        response = self._sdk().voice.agents.update(agent_id, sandbox=sandbox or sent_dm.omit, **body)
        if response.data is None:
            raise RuntimeError("Sent returned no agent.")
        return _agent_info(response.data)

    def rotate_agent_secret(self, agent_id: str) -> str:
        data = self._sdk().voice.agents.rotate_secret(agent_id).data
        if data is None or not data.signing_secret:
            raise RuntimeError("Sent did not return a signing secret.")
        return data.signing_secret

    def delete_agent(self, agent_id: str) -> None:
        self._sdk().voice.agents.delete(agent_id)

    def bind_number(self, number: str, agent_id: str) -> NumberInfo:
        sdk = self._sdk()
        try:
            response = sdk.channels.voice.update(number, agent_id=agent_id)
        except sent_dm.NotFoundError:
            created = sdk.channels.voice.create(number=number, agent_id=agent_id)
            if created.data is None:
                raise RuntimeError("Sent returned no number.") from None
            return _number_info(created.data)
        if response.data is None:
            raise RuntimeError("Sent returned no number.")
        return _number_info(response.data)

    def unbind_number(self, number: str) -> NumberInfo:
        response = self._sdk().channels.voice.update(number, agent_id=None)
        if response.data is None:
            raise RuntimeError("Sent returned no number.")
        return _number_info(response.data)

    def mint_voice_token(self, identity: str, number: str, ttl: int) -> VoiceToken:
        data = self._sdk().voice.tokens.create(identity=identity, number=number, ttl=ttl).data
        if data is None or not data.token:
            raise RuntimeError("Sent returned no voice token.")
        return VoiceToken(
            token=data.token,
            identity=data.identity or identity,
            number=data.number or number,
            expires_at=data.expires_at,
        )

    def voice_catalogue(self) -> list[str]:
        data = self._sdk().voice.catalogue.list().data
        return [voice.name for voice in (data.voices if data and data.voices else []) if voice.name]

    def list_webhooks(self) -> list[WebhookInfo]:
        return [_webhook_info(hook) for hook in self._sdk().webhooks.list(page_size=PAGE_SIZE)]

    def create_webhook(self, display_name: str, endpoint_url: str, event_types: list[str]) -> tuple[WebhookInfo, str]:
        response = self._sdk().webhooks.create(
            display_name=display_name, endpoint_url=endpoint_url, event_types=event_types
        )
        if response.data is None or not response.data.signing_secret:
            raise RuntimeError("Sent did not return a signing secret.")
        return _webhook_info(response.data), response.data.signing_secret

    def test_webhook(self, webhook_id: str, event_type: str) -> tuple[bool, str]:
        response = self._sdk().webhooks.test(webhook_id, event_type=event_type)
        data = response.data
        return bool(data.success) if data else False, (data.message if data else None) or ""

    def sms_markets(self) -> list[SmsMarket]:
        state = self._sdk().channels.list().data
        return [
            SmsMarket(
                country=(market.country or "").upper(),
                number_type=(market.number_type or "").upper(),
                status=market.status or "",
                active_numbers=sum(1 for number in market.numbers or [] if number.status == "ACTIVE"),
            )
            for market in (state.sms if state and state.sms else [])
        ]
