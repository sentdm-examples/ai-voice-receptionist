"""Which voice number a browser call can use, and the short-lived token that lets the page place it."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from .config import Settings
from .errors import explain_exception
from .phone import mask_phone
from .sentclient import NumberInfo, SentAdmin, VoiceToken

TOKEN_SECONDS = 900

NO_AGENT = "no_agent"
NO_NUMBER = "no_number"
CALLBACK_URL = "callback_url"
SENT_UNREACHABLE = "sent_unreachable"

NO_AGENT_REASON = (
    "No voice agent is configured. Run python -m receptionist.cli agent create and set SENT_VOICE_AGENT_ID."
)
NO_NUMBER_REASON = (
    "No voice number is bound to the voice agent. Run python -m receptionist.cli number bind +1... "
    "with one of your voice numbers."
)


@dataclass(frozen=True)
class WebCall:
    """Whether the page can place a call, the number it calls and, when it cannot, why."""

    available: bool
    number: str | None = None
    code: str | None = None
    reason: str | None = None


CALLBACK_FIX = "Bind a number without a callback URL, or remove the callback URL in the Sent dashboard."


def callback_reason(number: str) -> str:
    return (
        f"The number {mask_phone(number)} has a callback URL. Sent asks that address what to do with a call "
        "from the browser, and the call fails with callback_timeout when the address does not answer in time."
    )


def pick_line(numbers: list[NumberInfo], agent_id: str) -> tuple[NumberInfo | None, str | None]:
    """The bound number a browser call should use, or the code that says why there is none."""
    bound = [number for number in numbers if number.agent_id == agent_id]
    if not bound:
        return None, NO_NUMBER
    plain = [number for number in bound if not number.callback_url]
    if plain:
        return plain[0], None
    return bound[0], CALLBACK_URL


def find_web_call(settings: Settings, admin: SentAdmin) -> WebCall:
    if not settings.sent_voice_agent_id:
        return WebCall(False, None, NO_AGENT, NO_AGENT_REASON)
    try:
        numbers = admin.voice_numbers()
    except Exception as exc:
        return WebCall(False, None, SENT_UNREACHABLE, explain_exception(exc).text())
    line, code = pick_line(numbers, settings.sent_voice_agent_id)
    if line is None:
        return WebCall(False, None, code, NO_NUMBER_REASON)
    if code == CALLBACK_URL:
        return WebCall(False, line.number, code, f"{callback_reason(line.number)} {CALLBACK_FIX}")
    return WebCall(True, line.number)


def new_identity() -> str:
    """A fresh identity per page load, using only the characters Sent accepts."""
    return f"browser-{secrets.token_hex(8)}"


def mint_token(admin: SentAdmin, number: str) -> VoiceToken:
    return admin.mint_voice_token(new_identity(), number, TOKEN_SECONDS)
