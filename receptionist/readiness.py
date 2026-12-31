"""The checks behind `python -m receptionist.cli doctor` and the readiness card on the admin page."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import sent_dm

from .config import Settings
from .errors import explain_exception
from .handshake import VOICE_PATH
from .llm import LLM, LLMError, Message
from .phone import mask_phone
from .sentclient import AgentInfo, NumberInfo, SentAdmin, SmsGateway, SmsMarket
from .webcall import CALLBACK_FIX, CALLBACK_URL, callback_reason, pick_line

log = logging.getLogger("receptionist")

SUPPORT = "support@sent.dm"
OK, WARN, FAIL, SKIPPED = "ok", "warn", "fail", "skipped"
WEBHOOK_PATH = "/webhooks/sent"


@dataclass(frozen=True)
class Check:
    id: str
    label: str
    status: str
    detail: str
    fix: str | None = None


def _check(check_id: str, label: str, status: str, detail: str, fix: str | None = None) -> Check:
    return Check(check_id, label, status, detail, fix)


def _failed(check_id: str, label: str, exc: Exception) -> Check:
    explained = explain_exception(exc)
    if isinstance(exc, sent_dm.PermissionDeniedError | sent_dm.APIStatusError) and check_id == "voice_numbers":
        return _check(
            check_id,
            label,
            FAIL,
            explained.message,
            f"Phone calls must be enabled for the account by Sent. Email {SUPPORT} to ask for it.",
        )
    return _check(check_id, label, FAIL, explained.message, explained.fix)


def find_agent(settings: Settings, agents: list[AgentInfo]) -> AgentInfo | None:
    if settings.sent_voice_agent_id:
        return next((agent for agent in agents if agent.id == settings.sent_voice_agent_id), None)
    return next((agent for agent in agents if agent.name == settings.agent_name), None)


def check_agent(settings: Settings, agents: list[AgentInfo]) -> tuple[Check, AgentInfo | None]:
    label = "Voice agent"
    agent = find_agent(settings, agents)
    if agent is None:
        if settings.sent_voice_agent_id:
            return (
                _check(
                    "voice_agent",
                    label,
                    FAIL,
                    f"The voice agent {settings.sent_voice_agent_id} does not exist on this Sent account.",
                    "Run python -m receptionist.cli agent create and save the new id as SENT_VOICE_AGENT_ID.",
                ),
                None,
            )
        return (
            _check(
                "voice_agent",
                label,
                FAIL,
                f"No voice agent named {settings.agent_name} exists on this Sent account.",
                "Run python -m receptionist.cli agent create.",
            ),
            None,
        )
    problems: list[str] = []
    fixes: list[str] = []
    if agent.session_type != "text":
        problems.append(f"it is a {agent.session_type or 'unknown'} agent and this app needs a text agent")
    if settings.serving and not agent.websocket_url:
        problems.append("it has no websocket_url, so Sent never dials this app")
        fixes.append("Run python -m receptionist.cli agent update --websocket-url wss://YOUR-HOST/voice/ws.")
    if agent.websocket_url and not settings.serving:
        problems.append("it has a websocket_url, so Sent dials that address and never waits for this app")
        fixes.append(
            "Run python -m receptionist.cli agent update --connect so the agent waits for this app again, "
            "or set VOICE_MODE=serve to let Sent dial this app."
        )
    if "hangup" not in agent.tools:
        problems.append("it may not hang up")
    if problems:
        return (
            _check(
                "voice_agent",
                label,
                FAIL,
                f"The agent {agent.name} is set up wrongly: {'; '.join(problems)}.",
                " ".join(fixes or ["Run python -m receptionist.cli agent update to rewrite it from your settings."]),
            ),
            agent,
        )
    on_call_numbers = [
        number for number in dict.fromkeys((settings.on_call_number, *settings.on_call_numbers)) if number
    ]
    numbers = [number for number in dict.fromkeys((settings.front_desk_number, *on_call_numbers)) if number]
    if numbers and ("transfer" not in agent.tools or any(number not in agent.transfer_targets for number in numbers)):
        both = len(numbers) > 1
        if settings.on_call_schedule:
            fix = (
                "Run python -m receptionist.cli agent update so the front desk and every scheduled on-call number "
                "are transfer targets."
                if settings.front_desk_number
                else "Run python -m receptionist.cli agent update so every scheduled on-call number is a "
                "transfer target."
            )
        else:
            fix = "Run python -m receptionist.cli agent update so " + (
                "the front desk and the on-call number are transfer targets."
                if both
                else "the front desk is a transfer target."
            )
        return (
            _check(
                "voice_agent",
                label,
                WARN,
                f"The agent {agent.name} cannot transfer to {', '.join(mask_phone(number) for number in numbers)}.",
                fix,
            ),
            agent,
        )
    if not settings.sent_voice_agent_id:
        return (
            _check(
                "voice_agent",
                label,
                WARN,
                f"The agent {agent.name} exists, but SENT_VOICE_AGENT_ID is not set.",
                f"Set SENT_VOICE_AGENT_ID={agent.id} and restart the app.",
            ),
            agent,
        )
    if settings.serving:
        return _check("voice_agent", label, OK, f"The agent {agent.name} is a text agent that Sent dials."), agent
    return _check("voice_agent", label, OK, f"The agent {agent.name} is a text agent that Sent speaks for."), agent


def host_of(address: str) -> str:
    return (urlsplit(address).hostname or "").lower()


def check_serve_endpoint(settings: Settings, agent: AgentInfo | None) -> Check:
    """Whether Sent can reach this app and prove who it is. It reads the agent and the settings, and dials nothing."""
    label = "Voice endpoint"
    if not settings.sent_voice_signing_secret:
        return _check(
            "voice_endpoint",
            label,
            FAIL,
            "SENT_VOICE_SIGNING_SECRET is not set, so this app refuses every connection that Sent opens.",
            "Set it to the signing secret that agent create printed, or run python -m receptionist.cli agent "
            "rotate-secret for a new one, and deploy again.",
        )
    if agent is None or not agent.websocket_url:
        return _check("voice_endpoint", label, SKIPPED, "Not checked because the agent has no websocket_url yet.")
    host = host_of(agent.websocket_url)
    path = urlsplit(agent.websocket_url).path
    known = settings.known_hosts
    if path != VOICE_PATH:
        return _check(
            "voice_endpoint",
            label,
            WARN,
            f"The websocket_url of the agent ends in {path or '/'}, and this app listens on {VOICE_PATH}.",
            f"Run python -m receptionist.cli agent update --websocket-url wss://{host}{VOICE_PATH}.",
        )
    if known and host not in known:
        return _check(
            "voice_endpoint",
            label,
            WARN,
            f"The agent is dialled at {host}, but this app is served at {', '.join(known)}.",
            f"Run python -m receptionist.cli agent update --websocket-url wss://{known[0]}{VOICE_PATH}.",
        )
    if not known:
        return _check(
            "voice_endpoint",
            label,
            OK,
            f"The secret is set and Sent dials {host}. Set PUBLIC_BASE_URL to check the host against this app.",
        )
    return _check("voice_endpoint", label, OK, f"The secret is set and Sent dials {host}, which is this app.")


def check_binding(numbers: list[NumberInfo], agent: AgentInfo | None) -> Check:
    label = "Number routes to the agent"
    if agent is None:
        return _check("number_binding", label, SKIPPED, "Not checked because there is no voice agent yet.")
    bound = [number for number in numbers if number.agent_id == agent.id]
    if not bound:
        return _check(
            "number_binding",
            label,
            FAIL,
            "No voice number sends its calls to the agent.",
            "Run python -m receptionist.cli number bind +1... with one of your voice numbers.",
        )
    live = [number for number in bound if number.routes_to == "agent"]
    if live:
        return _check("number_binding", label, OK, f"{mask_phone(live[0].number)} sends its calls to the agent.")
    return _check(
        "number_binding",
        label,
        WARN,
        f"{mask_phone(bound[0].number)} is bound, but Sent still reads {bound[0].routes_to or 'unknown'}.",
        "Calls follow a change within about an hour. Check again later.",
    )


def check_browser_call(numbers: list[NumberInfo], agent: AgentInfo | None) -> Check:
    label = "Browser call"
    if agent is None:
        return _check("browser_call", label, SKIPPED, "Not checked because there is no voice agent yet.")
    line, code = pick_line(numbers, agent.id)
    if line is None:
        return _check(
            "browser_call",
            label,
            WARN,
            "No voice number is bound to the agent, so the Call from your browser card has no number to call.",
            "Run python -m receptionist.cli number bind +1... with one of your voice numbers.",
        )
    if code == CALLBACK_URL:
        return _check(
            "browser_call",
            label,
            WARN,
            callback_reason(line.number),
            CALLBACK_FIX,
        )
    return _check("browser_call", label, OK, f"{mask_phone(line.number)} can take a call from the admin page.")


async def _llm_check(settings: Settings, llm: LLM | None) -> Check:
    label = "Language model"
    if not settings.llm_api_key or llm is None:
        return _check(
            "llm",
            label,
            FAIL,
            "LLM_API_KEY is not set, so the assistant cannot answer a call.",
            f"Set LLM_PROVIDER ({settings.llm_provider}), LLM_API_KEY and, if needed, LLM_MODEL and LLM_BASE_URL.",
        )
    try:
        completion = await llm.complete(
            "You are a connectivity check. Reply with the single word ok.", [Message("user", "ping")], []
        )
    except LLMError as error:
        fix = (
            "Check LLM_API_KEY, LLM_MODEL and LLM_BASE_URL." if error.kind in ("auth", "bad_request") else "Try again."
        )
        return _check("llm", label, FAIL, error.message, fix)
    except Exception:
        log.exception("The language model check failed.")
        return _check("llm", label, FAIL, "The language model check failed.", "Look at the app log.")
    detail = f"{settings.llm_provider} model {settings.model_name} answered."
    if not completion.text and not completion.tool_calls:
        return _check("llm", label, WARN, f"{detail} The answer was empty.", "Check LLM_MODEL.")
    return _check("llm", label, OK, detail)


def _sender_check(markets: list[SmsMarket]) -> Check:
    label = "SMS sender"
    active = [m for m in markets if m.active_numbers > 0 or m.status == "ACTIVE"]
    if not active:
        return _check(
            "sms_sender",
            label,
            WARN,
            "No SMS sender is active on this account, so confirmation texts may not be delivered.",
            "Add an SMS sender under Channels in the Sent dashboard.",
        )
    countries = ", ".join(sorted({m.country for m in active}))
    us_ready = any(
        m.country == "US" and m.number_type in ("TEN_DLC", "10DLC") and m.status == "ACTIVE" for m in markets
    )
    if "US" in countries and not us_ready:
        return _check(
            "sms_sender",
            label,
            WARN,
            f"SMS is active in {countries}, but US numbers are not 10DLC registered.",
            "Texts to US phones need a registered sender. Finish 10DLC registration in the Sent dashboard.",
        )
    return _check("sms_sender", label, OK, f"SMS is active in {countries}.")


def _template_check(
    settings: Settings,
    statuses: dict[str, str],
    *,
    check_id: str = "sms_template",
    label: str = "Confirmation template",
    noun: str = "confirmation template",
    consequence: str = "Texts will be blocked.",
    setting: str = "TEMPLATE_WORK_ORDER",
    candidates: list[str] | None = None,
    level: str = FAIL,
) -> Check:
    if candidates is None:
        candidates = settings.work_order_candidates()
    approved = next((name for name in candidates if statuses.get(name) == "APPROVED"), None)
    if approved is None:
        states = ", ".join(f"{name} is {statuses.get(name, 'missing')}" for name in candidates)
        return _check(
            check_id,
            label,
            level,
            f"No approved {noun} ({states}). {consequence}",
            f"Run python -m receptionist.cli templates, then wait for approval or set {setting}.",
        )
    if approved != candidates[0]:
        return _check(
            check_id,
            label,
            OK,
            f"Using {approved} until {candidates[0]} is approved. It is {statuses.get(candidates[0], 'missing')}.",
        )
    return _check(check_id, label, OK, f"Using {approved}.")


def _more_template_checks(settings: Settings, statuses: dict[str, str]) -> list[Check]:
    """The two other ticket texts of the tenant line. Without them the ticket text still goes out, so a missing
    template is a warning and not a failure."""
    return [
        _template_check(
            settings,
            statuses,
            check_id="sms_template_update",
            label="Status update template",
            noun="status update template",
            consequence="Status updates will not reach tenants.",
            setting="TEMPLATE_WORK_ORDER_UPDATE",
            candidates=settings.work_order_update_candidates(),
            level=WARN,
        ),
        _template_check(
            settings,
            statuses,
            check_id="sms_template_alert",
            label="On-call alert template",
            noun="on-call alert template",
            consequence="Urgent tickets will not alert the on-call number.",
            setting="TEMPLATE_WORK_ORDER_ALERT",
            candidates=settings.work_order_alert_candidates(),
            level=WARN,
        ),
    ]


def check_on_call(settings: Settings, now: datetime | None = None) -> Check:
    label = "On-call number"
    number = settings.build_schedule().on_call_number(now or datetime.now(UTC), settings.on_call_number)
    if not number:
        if settings.on_call_schedule:
            return _check(
                "on_call",
                label,
                WARN,
                "No on-call number is set for today, so an emergency cannot be put through to a person.",
                "Set ON_CALL_NUMBER as the fallback or add today to ON_CALL_SCHEDULE, "
                "then run python -m receptionist.cli agent update.",
            )
        return _check(
            "on_call",
            label,
            WARN,
            "ON_CALL_NUMBER is not set, so an emergency cannot be put through to a person.",
            "Set ON_CALL_NUMBER to a full number such as +12125550100 and run python -m receptionist.cli agent update.",
        )
    uncovered = settings.uncovered_on_call_days()
    if uncovered:
        days_text = uncovered[0] if len(uncovered) == 1 else ", ".join(uncovered[:-1]) + f" and {uncovered[-1]}"
        return _check(
            "on_call",
            label,
            WARN,
            f"On call now: {mask_phone(number)}. ON_CALL_SCHEDULE has no number for {days_text}, "
            "and ON_CALL_NUMBER is not set. An emergency on those days is not put through to a person.",
            "Set ON_CALL_NUMBER as the fallback or add the missing days to ON_CALL_SCHEDULE, "
            "then run python -m receptionist.cli agent update.",
        )
    if settings.on_call_schedule:
        return _check("on_call", label, OK, f"On call now: {mask_phone(number)}.")
    return _check("on_call", label, OK, f"Emergencies go to {mask_phone(number)}.")


SENT_CHECKS = (
    ("voice_numbers", "Voice numbers"),
    ("voice_agent", "Voice agent"),
    ("voice_endpoint", "Voice endpoint"),
    ("number_binding", "Number routes to the agent"),
    ("browser_call", "Browser call"),
    ("webhook", "Call event webhook"),
    ("sms_sender", "SMS sender"),
    ("sms_template", "Confirmation template"),
)
MAINTENANCE_CHECKS = (
    ("sms_template_update", "Status update template"),
    ("sms_template_alert", "On-call alert template"),
)


def _skipped(reason: str, settings: Settings) -> list[Check]:
    wanted = (*SENT_CHECKS, *MAINTENANCE_CHECKS)
    return [
        _check(check_id, label, SKIPPED, reason)
        for check_id, label in wanted
        if check_id != "voice_endpoint" or settings.serving
    ]


async def _numbers_check(admin: SentAdmin) -> tuple[Check, list[NumberInfo]]:
    try:
        numbers = await asyncio.to_thread(admin.voice_numbers)
    except Exception as exc:
        return _failed("voice_numbers", "Voice numbers", exc), []
    active = [number for number in numbers if number.status == "ACTIVE"]
    if active:
        return _check(
            "voice_numbers", "Voice numbers", OK, f"{len(active)} voice number(s) have calls turned on."
        ), numbers
    return (
        _check(
            "voice_numbers",
            "Voice numbers",
            FAIL,
            "No number on this account has calls turned on.",
            f"Calls must be enabled for the account by Sent. Email {SUPPORT}, then turn calls on for a number.",
        ),
        numbers,
    )


async def _webhook_check(settings: Settings, admin: SentAdmin) -> Check:
    label = "Call event webhook"
    try:
        hooks = await asyncio.to_thread(admin.list_webhooks)
    except Exception as exc:
        return _failed("webhook", label, exc)
    listening = [
        hook
        for hook in hooks
        if hook.is_active and hook.endpoint_url.rstrip("/").endswith(WEBHOOK_PATH) and "call" in hook.event_types
    ]
    if not listening:
        return _check(
            "webhook",
            label,
            WARN,
            "No active webhook sends call events to this app, so the call log will lack Sent's own call events.",
            "Run python -m receptionist.cli webhook register https://your-address.",
        )
    if not settings.sent_dm_webhook_secret:
        return _check(
            "webhook",
            label,
            WARN,
            "A webhook exists, but SENT_DM_WEBHOOK_SECRET is not set, so this app rejects its events.",
            "Set SENT_DM_WEBHOOK_SECRET to the signing secret that was shown when the webhook was created.",
        )
    return _check("webhook", label, OK, "An active webhook sends call and text events.")


async def run_checks(
    settings: Settings,
    admin: SentAdmin,
    gateway: SmsGateway,
    llm: LLM | None,
    llm_check: Callable[[], Awaitable[Check]] | None = None,
    now: datetime | None = None,
) -> list[Check]:
    """Runs every check against the real account. A failing check never stops the others."""
    llm_task = asyncio.ensure_future(llm_check() if llm_check else _llm_check(settings, llm))
    checks: list[Check] = []
    if not settings.sent_dm_api_key:
        checks.append(
            _check(
                "api_key",
                "Sent API key",
                FAIL,
                "SENT_DM_API_KEY is not set.",
                "Create an API key in the Sent dashboard and set SENT_DM_API_KEY.",
            )
        )
        checks.extend(_skipped("Not checked because there is no Sent API key.", settings))
    else:
        try:
            name = await asyncio.to_thread(admin.account_name)
        except Exception as exc:
            checks.append(_failed("api_key", "Sent API key", exc))
            checks.extend(_skipped("Not checked because Sent refused the API key.", settings))
        else:
            checks.append(_check("api_key", "Sent API key", OK, f"Sent accepted the key for the account {name}."))
            numbers_check, numbers = await _numbers_check(admin)
            checks.append(numbers_check)
            agent: AgentInfo | None = None
            try:
                agent_check, agent = check_agent(settings, await asyncio.to_thread(admin.list_agents))
                checks.append(agent_check)
            except Exception as exc:
                checks.append(_failed("voice_agent", "Voice agent", exc))
            if settings.serving:
                checks.append(check_serve_endpoint(settings, agent))
            checks.append(check_binding(numbers, agent))
            checks.append(check_browser_call(numbers, agent))
            checks.append(await _webhook_check(settings, admin))
            try:
                checks.append(_sender_check(await asyncio.to_thread(admin.sms_markets)))
            except Exception as exc:
                checks.append(_failed("sms_sender", "SMS sender", exc))
            try:
                statuses = await asyncio.to_thread(gateway.template_statuses)
                checks.append(_template_check(settings, statuses))
                checks.extend(_more_template_checks(settings, statuses))
            except Exception as exc:
                checks.append(_failed("sms_template", "Confirmation template", exc))
    checks.append(await llm_task)
    checks.append(check_on_call(settings, now))
    return _order(checks)


ORDER = (
    "api_key",
    "voice_numbers",
    "voice_agent",
    "voice_endpoint",
    "number_binding",
    "browser_call",
    "webhook",
    "llm",
    "on_call",
    "sms_sender",
    "sms_template",
    "sms_template_update",
    "sms_template_alert",
)


def _order(checks: list[Check]) -> list[Check]:
    return sorted(checks, key=lambda check: ORDER.index(check.id) if check.id in ORDER else len(ORDER))


def overall(checks: list[Check]) -> str:
    if any(check.status == FAIL for check in checks):
        return FAIL
    if any(check.status == WARN for check in checks):
        return WARN
    return OK
