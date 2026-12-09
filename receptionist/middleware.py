from __future__ import annotations

from fastapi import HTTPException, Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import is_secure

MAX_BODY_BYTES = 100_000
TOO_LARGE = "The request is too large."

# The pages load their own script, style, font and image files only, and put no style or script in the markup. The
# browser call card needs more in connect-src, because the vendored voice client (static/vendor/sent-voice-client)
# fetches from the Sent API (token exchange and call events) and from the Sinch calling engine that Sent uses (REST
# calls to *.api.sinch.com and rtc.sinch.com). The call audio itself goes over WebRTC, which the policy does not
# cover.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self' wss: https://api.sent.dm https://*.api.sinch.com https://rtc.sinch.com; "
    "frame-ancestors 'none'"
)
HSTS = "max-age=31536000"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
}


class BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(413, TOO_LARGE)


class HardeningMiddleware:
    def __init__(self, app: ASGIApp, max_body: int = MAX_BODY_BYTES, proxy_hops: int = 0) -> None:
        self.app = app
        self.max_body = max_body
        self.proxy_hops = proxy_hops

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cache_rule = "no-store" if scope["path"].startswith("/api/") else "no-cache"
        secure = is_secure(Request(scope), self.proxy_hops)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if secure:
                    headers.setdefault("Strict-Transport-Security", HSTS)
                headers.setdefault("Cache-Control", cache_rule)
            await send(message)

        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_body:
            response = JSONResponse({"error": TOO_LARGE, "code": "too_large"}, status_code=413)
            await response(scope, receive, send_with_headers)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message: Message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:
                    raise BodyTooLarge
            return message

        await self.app(scope, limited_receive, send_with_headers)
