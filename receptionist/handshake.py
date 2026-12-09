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

from .verify import TOLERANCE_SECONDS, Delivery, HeaderError, check_timestamp, matching_signature

SUBPROTOCOL = frames.SUBPROTOCOL
VOICE_PATH = "/voice/ws"
MAX_URL_LENGTH = 2048
REMEMBERED_EVENTS = 2048
REMEMBER_SECONDS = 2 * TOLERANCE_SECONDS
BURST_SECONDS = 2.0


@dataclass(frozen=True)
class Refusal:
    """Why a handshake is turned away: the HTTP status to answer with and a line for the log and the body."""

    status: int
    code: str
    message: str


class ReplayGuard:
    """Remembers the signatures that were accepted, so a captured handshake cannot be played again.

    The signature covers only the agent id and the timestamp, which has a resolution of one second, so two real calls
    that start in the same second carry the same signature. `burst` is how many uses a key gets in the first
    `burst_seconds` after its first use. After that window the key is used up for as long as it is remembered.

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
        self._seen: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._lock = threading.Lock()

    def claim(self, key: str, *, burst: int = 1, burst_seconds: float = BURST_SECONDS) -> bool:
        """Takes the key. False when it was taken before and is still remembered, beyond the burst allowance."""
        with self._lock:
            now = self._clock()
            while self._seen:
                oldest, (at, _) = next(iter(self._seen.items()))
                if now - at <= self.keep and len(self._seen) < self.size:
                    break
                del self._seen[oldest]
            taken = self._seen.get(key)
            if taken is None:
                self._seen[key] = (now, 1)
                return True
            first, uses = taken
            if uses < burst and now - first <= burst_seconds:
                self._seen[key] = (first, uses + 1)
                return True
            return False


def verify_handshake(
    headers: Mapping[str, str],
    *,
    secret: str,
    agent_id: str,
    guard: ReplayGuard,
    now: float | None = None,
    burst: int = 1,
) -> Refusal | None:
    """Checks the three X-Webhook headers that Sent signs a handshake with. None means the connection may go on.

    The replay guard keys on the signed id, the timestamp and the signature that matched, which are the values the
    signature covers. The X-Webhook-Event-ID header is not signed, so it is not read: with it as the key, a captured
    handshake could be played again under a new value. Real calls that start in the same second share a signature,
    so a key allows `burst` uses (the call limit) in the first seconds after its first use and one use after that."""
    signed_id = headers.get("x-webhook-id")
    timestamp = headers.get("x-webhook-timestamp")
    signature = headers.get("x-webhook-signature")
    if not (signed_id and timestamp and signature):
        return Refusal(401, "missing_headers", "The signed handshake headers are missing.")
    try:
        check_timestamp(timestamp, time.time() if now is None else now)
    except HeaderError as error:
        return Refusal(401, error.code, error.message)
    matched = matching_signature(secret, Delivery(1, signed_id, timestamp, signature), b"")
    if matched is None:
        return Refusal(401, "bad_signature", "The handshake signature is not valid.")
    if not hmac.compare_digest(signed_id.encode(), agent_id.encode()):
        return Refusal(401, "wrong_agent", "The handshake is signed for another agent.")
    if not guard.claim(f"{signed_id}.{timestamp}.{matched}", burst=burst):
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
