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
    event_id: str
    timestamp: str
    signature: str


def read_headers(headers: Mapping[str, str]) -> Delivery:
    if "webhook-id" in headers:
        webhook_id = headers["webhook-id"]
        timestamp = headers.get("webhook-timestamp")
        signature = headers.get("webhook-signature")
        if not (webhook_id and timestamp and signature):
            raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
        return Delivery(2, webhook_id, webhook_id, timestamp, signature)
    signed_id = headers.get("x-webhook-id")
    event_id = headers.get("x-webhook-event-id")
    timestamp = headers.get("x-webhook-timestamp")
    signature = headers.get("x-webhook-signature")
    if not (signed_id and event_id and timestamp and signature):
        raise HeaderError("missing_headers", "Required webhook headers are missing.", 400)
    return Delivery(1, signed_id, event_id, timestamp, signature)


def check_timestamp(value: str, now: float) -> None:
    if not re.fullmatch(r"-?[0-9]+", value):
        raise HeaderError("invalid_timestamp", "The webhook timestamp is not an integer.", 400)
    if abs(now - float(value)) > TOLERANCE_SECONDS:
        raise HeaderError("timestamp_out_of_range", "The webhook timestamp is outside the allowed window.", 401)


def signature_matches(secret: str, delivery: Delivery, body: bytes) -> bool:
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (binascii.Error, ValueError):
        return False
    if not key:
        return False
    signed = f"{delivery.signed_id}.{delivery.timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    expected = ("v1," + base64.b64encode(digest).decode()).encode()
    matched = False
    for token in delivery.signature.split():
        if hmac.compare_digest(token.encode(), expected):
            matched = True
    return matched
