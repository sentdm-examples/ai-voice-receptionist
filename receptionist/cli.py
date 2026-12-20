"""`python -m receptionist.cli`: set up the Sent voice agent, check the account, try the assistant and run the app."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Sequence
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import TEMPLATE_FILES, ConfigError, Settings, load_settings
from .conversation import CallEnded, SpeechPort
from .errors import explain_exception
from .handshake import VOICE_PATH, validate_websocket_url
from .llm import LLM
from .phone import is_e164, mask_phone, normalize_phone
from .providers import create_llm
from .readiness import FAIL, OK, SKIPPED, Check, overall, run_checks
from .sentclient import AgentInfo, AgentSpec, SendRequest, SentAdmin, SentClient, SmsGateway, TemplateInfo

ENV_FILE = Path(".env")
WEBHOOK_NAME = "AI voice receptionist"
WEBHOOK_PATH = "/webhooks/sent"
USAGE = """Usage:
  python -m receptionist.cli agent create|update|show|delete|rotate-secret [--websocket-url wss://HOST/voice/ws|--connect]
  python -m receptionist.cli number list|bind <number>|unbind <number>
  python -m receptionist.cli webhook register <https-address>|test
  python -m receptionist.cli templates
  python -m receptionist.cli chat
  python -m receptionist.cli doctor
  python -m receptionist.cli run"""


def set_env_value(key: str, value: str, path: Path | None = None) -> None:
    path = path or ENV_FILE
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"{key}={value}"
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    if pattern.search(current):
        updated = pattern.sub(lambda _match: line, current, count=1)
    else:
        separator = "" if not current or current.endswith("\n") else "\n"
        updated = f"{current}{separator}{line}\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(updated)
    path.chmod(0o600)


def _say(message: str = "") -> None:
    print(message, flush=True)


def _fail(message: str) -> int:
    print(message, file=sys.stderr, flush=True)
    return 1


def agent_spec(
    settings: Settings, *, websocket_url: str | None = None, dial_in: bool = False, serving: bool | None = None
) -> AgentSpec:
    """The agent record. A call limit that was not set is shorter for an agent that Sent dials."""
    dialled = (settings.serving if serving is None else serving) or websocket_url is not None
    return AgentSpec(
        name=settings.agent_name,
        voice=settings.voice_name,
        language=settings.voice_language,
        max_call_seconds=settings.call_seconds_for(dialled),
        max_concurrent_calls=settings.max_concurrent_calls,
        front_desk=settings.front_desk_number or None,
        websocket_url=websocket_url,
        dial_in=dial_in,
        on_call=settings.on_call_number or None,
        scheduled_on_call=tuple(settings.on_call_numbers),
    )


def _describe(agent: AgentInfo) -> list[str]:
    targets = ", ".join(agent.transfer_targets) or "none"
    return [
        f"Agent {agent.name}",
        f"  id: {agent.id}",
        f"  session type: {agent.session_type}",
        f"  voice: {agent.voice or 'default'} ({agent.language or 'default'})",
        f"  tools: {', '.join(agent.tools) or 'none'}",
        f"  transfer targets: {targets}",
        f"  fallback: {agent.fallback or 'none, a call the agent cannot take is hung up'}",
        f"  limits: {agent.max_call_seconds} seconds, {agent.max_concurrent_calls} calls at once",
        f"  connects: {'Sent dials ' + agent.websocket_url if agent.websocket_url else 'this app connects in to Sent'}",
    ]


def _current_agent(settings: Settings, admin: SentAdmin) -> AgentInfo | None:
    if settings.sent_voice_agent_id:
        return admin.get_agent(settings.sent_voice_agent_id)
    return next((agent for agent in admin.list_agents() if agent.name == settings.agent_name), None)


def _show_secret(secret: str | None, *, rotated: bool = False) -> None:
    """Saves the signing secret to .env without printing it. Sent never shows it again."""
    if not secret:
        _say("Sent returned no signing secret. Run python -m receptionist.cli agent rotate-secret to get one.")
        return
    set_env_value("SENT_VOICE_SIGNING_SECRET", secret)
    _say("")
    _say("The signing secret was saved to .env as SENT_VOICE_SIGNING_SECRET. Sent shows it only once.")
    _say("Copy that value from .env to the deployed app and deploy it again.")
    if rotated:
        _say("The previous secret stopped signing at once, so calls fail until the deployed app has the new one.")


def agent_command(
    settings: Settings,
    admin: SentAdmin,
    action: str,
    *,
    sandbox: bool,
    yes: bool,
    websocket_url: str | None = None,
    connect: bool = False,
) -> int:
    address: str | None = None
    if websocket_url is not None:
        try:
            address = validate_websocket_url(websocket_url)
        except ValueError as error:
            return _fail(str(error))
    if address and connect:
        return _fail(
            "Use --websocket-url so that Sent dials this app, or --connect so that this app dials in, not both."
        )
    if action == "create":
        if address is None and settings.serving:
            return _fail(
                "VOICE_MODE is serve, so Sent must dial this app. Add --websocket-url wss://YOUR-HOST/voice/ws."
            )
        existing = next((a for a in admin.list_agents() if a.name == settings.agent_name), None)
        if existing is not None:
            return _fail(
                f"An agent named {settings.agent_name} already exists ({existing.id}). "
                f"Set SENT_VOICE_AGENT_ID={existing.id}, or run agent update to rewrite it from your settings."
            )
        try:
            voices = admin.voice_catalogue()
        except Exception:
            voices = []
        if voices and settings.voice_name not in voices:
            return _fail(
                f"The voice {settings.voice_name} is not in Sent's catalogue. Choose one of: {', '.join(voices)}."
            )
        created = admin.create_agent(agent_spec(settings, websocket_url=address), sandbox=sandbox)
        for line in _describe(created):
            _say(line)
        if sandbox:
            _say("Sandbox mode: Sent validated the agent and stored nothing.")
            return 0
        set_env_value("SENT_VOICE_AGENT_ID", created.id)
        _say("The agent id was saved to .env as SENT_VOICE_AGENT_ID.")
        if address:
            _show_secret(created.signing_secret)
            if urlsplit(address).path != VOICE_PATH:
                path = urlsplit(address).path or "/"
                _say(f"Note: this app listens on {VOICE_PATH}, and the address ends in {path}.")
        _say("Next: python -m receptionist.cli number bind <your voice number>")
        return 0

    agent = _current_agent(settings, admin)
    if agent is None:
        return _fail("There is no voice agent yet. Run python -m receptionist.cli agent create.")
    if action == "show":
        for line in _describe(agent):
            _say(line)
        bound = [n for n in admin.voice_numbers() if n.agent_id == agent.id]
        _say(f"  numbers: {', '.join(f'{n.number} ({n.routes_to})' for n in bound) or 'none bound'}")
        return 0
    if action == "update":
        dialled = address is not None or ((settings.serving or agent.websocket_url is not None) and not connect)
        spec = agent_spec(settings, websocket_url=address, dial_in=connect, serving=dialled)
        updated = admin.update_agent(agent.id, spec, sandbox=sandbox)
        for line in _describe(updated):
            _say(line)
        _say("Sandbox mode: nothing was written." if sandbox else "Calls that start from now on use the new settings.")
        if address and not sandbox and not settings.sent_voice_signing_secret:
            _say("The signing secret is not set. Run python -m receptionist.cli agent rotate-secret to get one.")
        return 0
    if action == "rotate-secret":
        if sandbox:
            return _fail("rotate-secret has no sandbox mode.")
        _show_secret(admin.rotate_agent_secret(agent.id), rotated=True)
        return 0
    if not yes:
        return _fail(f"This deletes the agent {agent.name} ({agent.id}). Run the command again with --yes to confirm.")
    admin.delete_agent(agent.id)
    _say(f"Deleted the agent {agent.name}. Remove SENT_VOICE_AGENT_ID from .env.")
    return 0


def number_command(settings: Settings, admin: SentAdmin, action: str, number: str | None) -> int:
    if action == "list":
        numbers = admin.voice_numbers()
        if not numbers:
            _say("No number has calls turned on. Calls must be enabled for the account by Sent (support@sent.dm).")
            return 0
        for item in numbers:
            state = f"routes to {item.routes_to or 'unknown'}, agent {item.agent_id or 'none'}"
            _say(f"{item.number}  {item.status}  {state}")
        return 0
    assert number is not None
    normalized = normalize_phone(number, settings.default_country_code)
    if normalized is None or not is_e164(normalized):
        return _fail("The number must be a full international number such as +12125550100.")
    if action == "unbind":
        result = admin.unbind_number(normalized)
        _say(f"{result.number} no longer sends its calls to an agent. It now routes to {result.routes_to or 'nobody'}.")
        return 0
    agent = _current_agent(settings, admin)
    if agent is None:
        return _fail("There is no voice agent yet. Run python -m receptionist.cli agent create.")
    result = admin.bind_number(normalized, agent.id)
    _say(f"{result.number} now sends its calls to {agent.name}. Sent reads routes_to as {result.routes_to}.")
    _say("Calls follow the change within about an hour. Run doctor to see when routes_to settles to agent.")
    return 0


def webhook_command(settings: Settings, admin: SentAdmin, action: str, address: str | None, event: str) -> int:
    if action == "register":
        assert address is not None
        if not address.startswith("https://"):
            return _fail("The webhook address must start with https://")
    hooks = admin.list_webhooks()
    if action == "register":
        assert address is not None
        endpoint = f"{address.rstrip('/')}{WEBHOOK_PATH}"
        same = next((hook for hook in hooks if hook.endpoint_url == endpoint), None)
        if same is not None:
            return _fail(
                f"A webhook for {endpoint} already exists ({same.id}). Its signing secret is not shown again. "
                "Rotate it in the Sent dashboard, or delete the webhook and register it again."
            )
        hook, secret = admin.create_webhook(WEBHOOK_NAME, endpoint, ["call", "message"])
        set_env_value("SENT_DM_WEBHOOK_SECRET", secret)
        _say(f"Webhook registered: {hook.endpoint_url}")
        _say("The signing secret was saved to .env as SENT_DM_WEBHOOK_SECRET. Restart the app to use it.")
        return 0
    ours = [hook for hook in hooks if hook.endpoint_url.rstrip("/").endswith(WEBHOOK_PATH) and hook.is_active]
    if not ours:
        return _fail("No active webhook for this app exists. Run python -m receptionist.cli webhook register first.")
    ok, message = admin.test_webhook(ours[0].id, event)
    _say(f"Sent queued a test {event} event for {ours[0].endpoint_url}. {message}".strip())
    return 0 if ok else 1


def templates_command(settings: Settings, admin: SentAdmin, gateway: SmsGateway) -> int:
    refused = False
    statuses = dict(gateway.template_statuses())
    folder = resources.files("receptionist").joinpath("templates")
    for entry in sorted(folder.iterdir(), key=lambda item: item.name):
        if not entry.name.endswith(".json") or entry.name.removesuffix(".json") not in TEMPLATE_FILES:
            continue
        definition = json.loads(entry.read_text(encoding="utf-8"))
        name = definition["name"]
        if name in statuses:
            if statuses[name] != "DRAFT":
                _say(f"{name}: already exists, skipped")
                continue
            line, status = resubmit_draft(admin, definition)
            _say(line)
            if status is None:
                refused = True
            else:
                statuses[name] = status
            continue
        created_status = admin.create_template(definition)
        statuses[name] = created_status
        _say(f"{name}: created, status {created_status}")
    missing = False
    wanted = (
        ("Ticket confirmation", settings.work_order_candidates()),
        ("Status update", settings.work_order_update_candidates()),
        ("On-call alert", settings.work_order_alert_candidates()),
    )
    for label, candidates in wanted:
        approved = next((name for name in candidates if statuses.get(name) == "APPROVED"), None)
        _say(f"{label}: {approved or 'none approved yet'}")
        missing = missing or approved is None
    return 1 if missing or refused else 0


def newest_draft(copies: Sequence[TemplateInfo]) -> TemplateInfo | None:
    drafts = [copy for copy in copies if copy.status == "DRAFT"]
    return max(drafts, key=lambda copy: copy.created_at) if drafts else None


def resubmit_draft(admin: SentAdmin, definition: dict[str, Any]) -> tuple[str, str | None]:
    """Submit an existing draft again. Returns the line to print and the new status, or None when Sent refused."""
    name = definition["name"]
    try:
        copies = admin.find_templates(name)
        draft = newest_draft(copies)
        if draft is None:
            return f"{name}: already exists, skipped", "DRAFT"
        status = admin.submit_template(draft.id, definition)
    except Exception as exc:
        return f"{name}: {explain_exception(exc).text()}", None
    if len(copies) > 1:
        return f"{name}: {len(copies)} copies exist, newest draft submitted for review, status {status}", status
    return f"{name}: was a draft, submitted for review, status {status}", status


def format_checks(checks: Sequence[Check]) -> list[str]:
    lines = []
    for check in checks:
        lines.append(f"{check.status.upper():<8}{check.label}: {check.detail}")
        if check.fix and check.status not in (OK, SKIPPED):
            lines.append(f"        {check.fix}")
    return lines


async def doctor_command(settings: Settings, admin: SentAdmin, gateway: SmsGateway, llm: LLM | None) -> int:
    checks = await run_checks(settings, admin, gateway, llm)
    for line in format_checks(checks):
        _say(line)
    status = overall(checks)
    failed = sum(1 for check in checks if check.status == FAIL)
    _say("")
    _say("Ready for calls." if status == OK else f"{failed} check(s) failed." if failed else "Ready, with warnings.")
    return 1 if failed else 0


class ConsolePort(SpeechPort):
    """The chat command's stand-in for a phone call: speech is printed, a transfer or a hangup ends the chat."""

    def __init__(self, names: dict[str, str] | None = None) -> None:
        self.ended = False
        self.names = names or {}

    async def say(self, text: str) -> None:
        _say(f"Receptionist: {text}")

    async def clear(self) -> None:
        return None

    async def transfer(self, number: str) -> bool:
        _say(f"[The call would be transferred to {self.names.get(number, 'the front desk')}, {mask_phone(number)}.]")
        self.ended = True
        return True

    async def hangup(self) -> None:
        _say("[The call would end here.]")
        self.ended = True


class ConsoleSms:
    """Prints the text that a ticket would send. Nothing leaves this machine."""

    def __init__(self) -> None:
        self.count = 0

    def send(self, request: SendRequest) -> str:
        self.count += 1
        _say(f"[Text to {mask_phone(request.to)} with template {request.template}: {request.parameters}]")
        return f"console-{self.count}"

    def template_statuses(self) -> dict[str, str]:
        return {}


async def chat_command(settings: Settings, caller: str | None) -> int:
    from .main import build_state
    from .tools import CallContext

    if not settings.llm_api_key:
        return _fail("LLM_API_KEY is not set. Chat uses your real language model, so it needs a key.")
    scratch = settings.model_copy(update={"database_url": "sqlite:///:memory:", "sent_voice_agent_id": ""})
    state = build_state(scratch, gateway=ConsoleSms(), admin=None, llm=create_llm(scratch))
    on_call_numbers = dict.fromkeys(number for number in (settings.on_call_number, *settings.on_call_numbers) if number)
    names = dict.fromkeys(on_call_numbers, "the on-call team") or None
    port = ConsolePort(names)
    ctx = CallContext(call_id="chat", caller=caller)
    await asyncio.to_thread(state.call_log.session_started, "chat", "chat", caller, None, state.clock.now())
    conversation = state.manager.build(ctx, port)
    _say("Chat is a developer tool. It runs the same conversation engine as a phone call, with your real language")
    _say("model, a pretend call and no text messages. Nothing is sent to Sent. Type a line to speak, an empty line")
    _say(f"or Ctrl+D to stop. The caller number is {mask_phone(caller) if caller else 'hidden'}.")
    _say("")
    await conversation.start()
    loop = asyncio.get_running_loop()
    try:
        while not port.ended and not conversation.done:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line or not line.strip():
                break
            await conversation.hear(line.strip())
            await conversation.wait_idle()
    except CallEnded:
        pass
    finally:
        await conversation.finish("chat_closed")
        await state.llm.aclose()
        state.db.dispose()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m receptionist.cli", usage=USAGE)
    commands = parser.add_subparsers(dest="command", required=True)
    agent = commands.add_parser("agent")
    agent.add_argument("action", choices=["create", "update", "show", "delete", "rotate-secret"])
    agent.add_argument("--sandbox", action="store_true", help="validate only, write nothing")
    agent.add_argument("--websocket-url", help="the wss:// address that Sent dials for each call, such as .../voice/ws")
    agent.add_argument("--connect", action="store_true", help="update: make the agent dial in to Sent again")
    agent.add_argument("--yes", action="store_true", help="confirm a delete")
    number = commands.add_parser("number")
    number.add_argument("action", choices=["list", "bind", "unbind"])
    number.add_argument("number", nargs="?")
    webhook = commands.add_parser("webhook")
    webhook.add_argument("action", choices=["register", "test"])
    webhook.add_argument("address", nargs="?")
    webhook.add_argument("--event", default="call.completed")
    commands.add_parser("templates")
    chat = commands.add_parser("chat")
    chat.add_argument("--from", dest="caller", default="+14155550100", help="the caller number, or hidden")
    commands.add_parser("doctor")
    commands.add_parser("run")
    return parser


async def run_doctor(settings: Settings, admin: SentAdmin, gateway: SmsGateway, llm: LLM | None) -> int:
    own = llm is None and bool(settings.llm_api_key)
    client = create_llm(settings) if own else llm
    try:
        return await doctor_command(settings, admin, gateway, client)
    finally:
        if own and client is not None:
            await client.aclose()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    admin: SentAdmin | None = None,
    gateway: SmsGateway | None = None,
    llm: LLM | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exit_request:
        return int(exit_request.code) if isinstance(exit_request.code, int) else 2
    if (args.command in ("number",) and args.action in ("bind", "unbind") and not args.number) or (
        args.command == "webhook" and args.action == "register" and not args.address
    ):
        print(USAGE, file=sys.stderr)
        return 2

    try:
        settings = settings or load_settings()
    except ConfigError as error:
        print(f"The settings are not valid:\n{error}", file=sys.stderr)
        return 2

    if args.command == "run":
        from .runner import configure_logging, serve

        configure_logging()
        try:
            return asyncio.run(serve(settings))
        except KeyboardInterrupt:
            return 130
    if args.command == "chat":
        caller = (
            None if args.caller.lower() == "hidden" else normalize_phone(args.caller, settings.default_country_code)
        )
        if args.caller.lower() != "hidden" and caller is None:
            return _fail("The caller number must be a full international number such as +14155550100, or hidden.")
        return asyncio.run(chat_command(settings, caller))

    if not settings.sent_dm_api_key and args.command != "doctor":
        return _fail("SENT_DM_API_KEY is not set. Add it to .env first.")
    sent = SentClient(settings.sent_dm_api_key, settings.sent_sandbox, settings.sent_base_url)
    admin = admin or sent
    gateway = gateway or sent
    try:
        if args.command == "agent":
            return agent_command(
                settings,
                admin,
                args.action,
                sandbox=args.sandbox,
                yes=args.yes,
                websocket_url=args.websocket_url,
                connect=args.connect,
            )
        if args.command == "number":
            return number_command(settings, admin, args.action, args.number)
        if args.command == "webhook":
            return webhook_command(settings, admin, args.action, args.address, args.event)
        if args.command == "templates":
            return templates_command(settings, admin, gateway)
        return asyncio.run(run_doctor(settings, admin, gateway, llm))
    except Exception as exc:
        return _fail(explain_exception(exc).text())


if __name__ == "__main__":
    sys.exit(main())
