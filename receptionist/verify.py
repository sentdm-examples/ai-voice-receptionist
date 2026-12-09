import base64
import binascii
import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass

TOLERANCE_SECONDS = 300


class HeaderError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Delivery:
    version: int
    signed_id: str
    timestamp: str
    signature: str

    def dedupe_key(self, body: bytes) -> str:
        """What names this event in the table of seen events: a digest of the signed id and the body, both of which
        the signature covers. The `x-webhook-event-id` header is not signed, so whoever holds one captured request
        could replay it under a new value of it. A retry of the same event has the same body, and the key is the same
        for the `webhook-*` and the `x-webhook-*` form of one signed message."""
        digest = hashlib.sha256(self.signed_id.encode() + b"\n" + body)
        return digest.hexdigest()


def read_headers(headers: Mapping[str, str]) -> Delivery:
    if "webhook-id" in headers:
        webhook_id = headers["webhook-id"]
        timestamp = headers.get("webhook-timestamp")
        signature = headers.get("webhook-signature")
        if not (webhook_id and timestamp and signature):
            raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
        return Delivery(2, webhook_id, timestamp, signature)
    signed_id = headers.get("x-webhook-id")
    timestamp = headers.get("x-webhook-timestamp")
    signature = headers.get("x-webhook-signature")
    if not (signed_id and timestamp and signature):
        raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
    return Delivery(1, signed_id, timestamp, signature)


def check_timestamp(value: str, now: float) -> None:
    if not re.fullmatch(r"-?[0-9]+", value):
        raise HeaderError("invalid_timestamp", "The webhook timestamp is not an integer.", 400)
    if abs(now - float(value)) > TOLERANCE_SECONDS:
        raise HeaderError("timestamp_out_of_range", "The webhook timestamp is outside the allowed window.", 401)


def matching_signature(secret: str, delivery: Delivery, body: bytes) -> str | None:
    """The entry of the signature header that is valid for this delivery, or None. The header may list several
    entries, and only the valid one is covered by the signature check, so a replay guard keys on this entry and
    never on the whole header."""
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not key:
        return None
    signed = f"{delivery.signed_id}.{delivery.timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    expected = ("v1," + base64.b64encode(digest).decode()).encode()
    matched: str | None = None
    for token in delivery.signature.split():
        if hmac.compare_digest(token.encode(), expected):
            matched = token
    return matched
