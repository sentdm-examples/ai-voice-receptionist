from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import Request, Response

from .errors import ApiError
from .ratelimit import RateLimiter

SESSION_COOKIE = "receptionist_admin_session"
SESSION_SECONDS = 12 * 60 * 60
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 5 * 60
MAX_EXPIRY_DIGITS = 12


def client_address(request: Request, proxy_hops: int) -> str:
    forwarded = request.headers.get("x-forwarded-for") if proxy_hops else None
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            return parts[max(0, len(parts) - proxy_hops)]
    return request.client.host if request.client else "unknown"


def is_secure(request: Request, proxy_hops: int) -> bool:
    if request.url.scheme == "https":
        return True
    if not proxy_hops:
        return False
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


def is_same_origin(request: Request) -> bool:
    """True when the request has no Origin header, or an Origin whose host is the host that was asked for. A browser
    sends Origin on a cross-site POST, so a page on another site cannot act with the cookie of the admin."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    host = request.headers.get("host", "").lower()
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return bool(host) and parts.scheme in ("http", "https") and parts.netloc.lower() == host


class AdminAuth:
    def __init__(
        self,
        password: str,
        proxy_hops: int = 0,
        clock: Callable[[], float] = time.time,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.password = password
        self.proxy_hops = proxy_hops
        self._clock = clock
        self._failures = limiter or RateLimiter(MAX_FAILURES, FAILURE_WINDOW_SECONDS)
        self._key: bytes | None = None

    @property
    def required(self) -> bool:
        return self.password != ""

    def _session_key(self) -> bytes:
        """The cookie signing key, derived from the password with scrypt so the password never keys the HMAC."""
        if self._key is None:
            self._key = hashlib.scrypt(self.password.encode(), salt=b"admin-session-key", n=2**14, r=8, p=1, dklen=32)
        return self._key

    def _sign(self, expires: str) -> str:
        digest = hmac.new(self._session_key(), f"admin-session:{expires}".encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def signed_in(self, request: Request) -> bool:
        if not self.required:
            return True
        expires, _, signature = (request.cookies.get(SESSION_COOKIE) or "").partition(".")
        if not (expires.isascii() and expires.isdigit() and len(expires) <= MAX_EXPIRY_DIGITS) or not signature:
            return False
        return int(expires) > self._clock() and hmac.compare_digest(signature.encode(), self._sign(expires).encode())

    def require(self, request: Request) -> None:
        if not self.signed_in(request):
            raise ApiError(401, "Sign in to continue.", "unauthorized")

    def _cookie(self, request: Request, response: Response, value: str, max_age: int) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            value,
            max_age=max_age,
            path="/",
            httponly=True,
            samesite="lax",
            secure=is_secure(request, self.proxy_hops),
        )

    def login(self, request: Request, response: Response, password: str) -> None:
        if not self.required:
            return
        key = client_address(request, self.proxy_hops)
        if self._failures.blocked(key):
            raise ApiError(429, "Too many attempts. Try again in a few minutes.", "rate_limited")
        if not hmac.compare_digest(password.encode(), self.password.encode()):
            self._failures.record(key)
            raise ApiError(401, "That password is not right.", "bad_password")
        self._failures.clear(key)
        expires = str(int(self._clock()) + SESSION_SECONDS)
        self._cookie(request, response, f"{expires}.{self._sign(expires)}", SESSION_SECONDS)

    def logout(self, request: Request, response: Response) -> None:
        self._cookie(request, response, "", 0)
