"""The handshake of a connection that Sent opens: who may connect, and the address that Sent is told to dial."""

from __future__ import annotations

import hmac
import ipaddress
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from sentdm_voice_agents import frames

from .verify import TOLERANCE_SECONDS, Delivery, HeaderError, check_timestamp, signature_matches

SUBPROTOCOL = frames.SUBPROTOCOL
VOICE_PATH = "/voice/ws"
MAX_URL_LENGTH = 2048
REMEMBERED_EVENTS = 2048
REMEMBER_SECONDS = 2 * TOLERANCE_SECONDS


@dataclass(frozen=True)
class Refusal:
    """Why a handshake is turned away: the HTTP status to answer with and a line for the log and the body."""

    status: int
    code: str
    message: str


class ReplayGuard:
    """Remembers the event ids that were accepted, so a captured handshake cannot be played again.

    The set lives in one process and is bounded, so it is a best effort across serverless instances. The call log
    adds a second check on the session id, which every instance reads.
    """

    def __init__(
        self,
        size: int = REMEMBERED_EVENTS,
        keep_seconds: float = REMEMBER_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.size = size
        self.keep = keep_seconds
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def claim(self, event_id: str) -> bool:
        """Takes the id. False when it was taken before and is still remembered."""
        with self._lock:
            now = self._clock()
            while self._seen:
                oldest, at = next(iter(self._seen.items()))
                if now - at <= self.keep and len(self._seen) < self.size:
                    break
                del self._seen[oldest]
            if event_id in self._seen:
                return False
            self._seen[event_id] = now
            return True


def verify_handshake(
    headers: Mapping[str, str],
    *,
    secret: str,
    agent_id: str,
    guard: ReplayGuard,
    now: float | None = None,
) -> Refusal | None:
    """Checks the four X-Webhook headers that Sent signs a handshake with. None means the connection may go on."""
    signed_id = headers.get("x-webhook-id")
    event_id = headers.get("x-webhook-event-id")
    timestamp = headers.get("x-webhook-timestamp")
    signature = headers.get("x-webhook-signature")
    if not (signed_id and event_id and timestamp and signature):
        return Refusal(401, "missing_headers", "The signed handshake headers are missing.")
    try:
        check_timestamp(timestamp, time.time() if now is None else now)
    except HeaderError as error:
        return Refusal(401, error.code, error.message)
    if not signature_matches(secret, Delivery(1, signed_id, event_id, timestamp, signature), b""):
        return Refusal(401, "bad_signature", "The handshake signature is not valid.")
    if not hmac.compare_digest(signed_id.encode(), agent_id.encode()):
        return Refusal(401, "wrong_agent", "The handshake is signed for another agent.")
    if not guard.claim(event_id):
        return Refusal(401, "replayed", "This handshake was already used.")
    return None


def validate_websocket_url(value: str) -> str:
    """The address to give Sent for an agent that Sent dials. Raises ValueError with a plain message."""
    url = value.strip()
    if not url:
        raise ValueError("The WebSocket address is empty.")
    if len(url) > MAX_URL_LENGTH:
        raise ValueError(f"The WebSocket address is longer than {MAX_URL_LENGTH} characters.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("The WebSocket address is not a valid URL.") from None
    if parts.scheme != "wss":
        raise ValueError("The WebSocket address must start with wss://, because Sent only dials encrypted addresses.")
    host = parts.hostname
    if not host:
        raise ValueError("The WebSocket address has no host name.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("The WebSocket address must not contain a user name or password.")
    if parts.query or parts.fragment:
        raise ValueError(
            "The WebSocket address must not carry a query or a fragment. "
            "Sent signs the handshake, so no secret belongs in the address."
        )
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("The WebSocket address has an invalid port.")
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Sent dials public hosts only, so the address cannot point at this machine or a private name.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return url
    if not literal.is_global:
        raise ValueError("Sent dials public addresses only, so a private or loopback address cannot work.")
    return url
