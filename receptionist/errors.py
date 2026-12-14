from __future__ import annotations

from dataclasses import dataclass

import sent_dm


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


class MissingApiKeyError(Exception):
    pass


class AcceptedWithoutId(RuntimeError):
    """Sent accepted the request but the answer named no message id.

    The text may exist, so a retry has to reuse the idempotency key. A plain
    RuntimeError stays a definite failure, which keeps the tests and the callers
    that only mean "the gateway broke" on the rotating path.
    """


@dataclass(frozen=True)
class Explained:
    message: str
    fix: str | None
    code: str | None = None

    def text(self) -> str:
        return f"{self.message} {self.fix}".strip() if self.fix else self.message


CODES: dict[str, tuple[str, str]] = {
    "BUSINESS_035": (
        "The Sent account is not onboarded yet, so it can only text its own verified number.",
        "Finish identity and business verification in the Sent dashboard, or test with the verified number.",
    ),
    "DELIVERY_003": (
        "The Sent account has no sender set up for this destination on this channel.",
        "Add a sender for the country under Channels. For US numbers, finish 10DLC registration.",
    ),
    "DELIVERY_004": (
        "Sending to this destination is not allowed right now.",
        "Check the sender status under Channels and wait for it to show ACTIVE.",
    ),
    "BUSINESS_004": (
        "The caller opted out of text messages.",
        "Do not text this number again until the caller opts back in.",
    ),
    "BUSINESS_003": (
        "The Sent account is out of credit.",
        "Add credit under Billing in the Sent dashboard.",
    ),
    "BUSINESS_005": (
        "The confirmation template is not approved yet.",
        "Wait for approval, or set another name in TEMPLATE_WORK_ORDER.",
    ),
    "VALIDATION_008": (
        "Sent rejected a value in the template.",
        "Check the customer name and the service name for unusual characters.",
    ),
    "AUTH_006": (
        "The Sent account has not finished identity verification.",
        "Complete verification in the Sent dashboard.",
    ),
    "AUTH_007": (
        "The Sent account has no messaging channel set up.",
        "Set up an SMS sender in the Sent dashboard.",
    ),
    "BUSINESS_031": (
        "The Sent account already has as many voice agents as it may.",
        "Delete one with agent delete, then create this one.",
    ),
    "CONFLICT_014": (
        "A voice number still sends calls to this agent, or another agent lists it as a transfer target.",
        "Run number unbind for each number first.",
    ),
    "BUSINESS_027": (
        "The phone provider could not move the number.",
        "Run the command again. Nothing was changed.",
    ),
    "BUSINESS_022": (
        "That number is not one the Sent account holds.",
        "Run number list to see the numbers on the account.",
    ),
    "RESOURCE_013": (
        "Sent could not find that voice agent or voice number.",
        "Run agent show and number list to see what exists.",
    ),
}

DEFAULT_MESSAGE = "Sent could not complete the request."
DEFAULT_FIX = "Look the code up in the Sent error catalog, then try again."


def explain_code(code: str | None, reason: str | None = None) -> Explained:
    known = CODES.get(code) if code else None
    if known:
        return Explained(known[0], known[1], code)
    message = (reason or "").strip() or DEFAULT_MESSAGE
    return Explained(
        message, DEFAULT_FIX if code else "Try again. If it keeps failing, check the Sent dashboard.", code
    )


def _body_error(exc: sent_dm.APIStatusError) -> tuple[str | None, str | None, str | None]:
    body = exc.body
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, None, None
    code = error.get("code")
    message = error.get("message")
    details = error.get("details")
    spelled = None
    if isinstance(details, dict) and details:
        spelled = " ".join(
            f"{field}: {' '.join(str(item) for item in items) if isinstance(items, list) else items}"
            for field, items in details.items()
        )
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
        spelled,
    )


def ambiguous_failure(exc: Exception) -> bool:
    """True when the request may have reached Sent and been accepted.

    A timeout, a dropped connection, a 5xx or an answer with no message id
    leaves the outcome unknown: Sent may have sent the text. The same
    idempotency key must go out again so a retry cannot send it twice. Every
    other failure is a definite rejection, where a new key is right because the
    first request never landed.
    """
    if isinstance(exc, AcceptedWithoutId | sent_dm.APITimeoutError | sent_dm.APIConnectionError):
        return True
    # Only a 4xx is Sent saying it refused the request; a 5xx says nothing about
    # whether the send was applied.
    return isinstance(exc, sent_dm.APIStatusError) and exc.status_code >= 500


def explain_exception(exc: Exception) -> Explained:
    if isinstance(exc, MissingApiKeyError):
        return Explained("No Sent API key is set.", "Add SENT_DM_API_KEY to your environment and restart the app.")
    if isinstance(exc, sent_dm.APIStatusError):
        code, message, details = _body_error(exc)
        if code in CODES:
            return explain_code(code, message)
        if isinstance(exc, sent_dm.AuthenticationError):
            return Explained("Sent rejected the API key.", "Check SENT_DM_API_KEY.", code)
        if isinstance(exc, sent_dm.PermissionDeniedError):
            return Explained(
                "Sent refused this request for the account.",
                "Check that the key belongs to the account that owns the resource.",
                code,
            )
        if isinstance(exc, sent_dm.NotFoundError):
            return Explained("Sent could not find that resource.", "Check the name or id and that it exists.", code)
        if isinstance(exc, sent_dm.ConflictError):
            return Explained(
                f"Sent refused the change. {message or ''}".strip(), "Resolve the conflict and retry.", code
            )
        if isinstance(exc, sent_dm.RateLimitError):
            return Explained("Sent is rate limiting requests.", "Wait a moment, then try again.", code)
        if isinstance(exc, sent_dm.BadRequestError | sent_dm.UnprocessableEntityError):
            detail = " ".join(part for part in (message, details) if part)
            return Explained(f"Sent rejected the request. {detail}".strip(), "Check the values, then try again.", code)
        return Explained(
            f"Sent returned an error ({exc.status_code}).",
            "Try again. If it keeps failing, check the Sent status page.",
            code,
        )
    if isinstance(exc, sent_dm.APITimeoutError):
        return Explained("Sent did not answer in time.", "Try again in a moment.")
    if isinstance(exc, sent_dm.APIConnectionError):
        return Explained("Could not reach Sent.", "Check the network connection, then try again.")
    return Explained("Something went wrong while contacting Sent.", "Try again.")
