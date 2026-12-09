from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from receptionist.auth import SESSION_COOKIE, AdminAuth
from receptionist.main import create_app

from .conftest import FRONT_DESK, PASSWORD, Env, FakeClock

ADMIN_ROUTES = [
    ("get", "/api/admin/summary"),
    ("get", "/api/admin/readiness"),
    ("get", "/api/admin/calls"),
    ("get", "/api/admin/calls/call_1"),
    ("get", "/api/admin/web-call"),
    ("post", "/api/admin/web-call/token"),
    ("get", "/api/admin/work-orders"),
    ("get", "/api/admin/work-orders/WO-1001"),
    ("post", "/api/admin/work-orders/WO-1001/status"),
    ("post", "/api/admin/work-orders/WO-1001/resend-text"),
    ("get", "/api/admin/messages"),
    ("get", "/api/admin/messages/MSG-2001"),
    ("post", "/api/admin/messages/MSG-2001/status"),
]


def anonymous(env: Env, clock: FakeClock | None = None) -> TestClient:
    """A browser with no session, and its own login counters."""
    now = (lambda: clock.now().timestamp()) if clock else time.time
    auth = AdminAuth(env.settings.admin_password, env.settings.proxy_hops, clock=now)
    fresh = dataclasses.replace(env.state, auth=auth)
    return TestClient(create_app(env.settings, state=fresh), raise_server_exceptions=False)


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_need_a_session(env: Env, method: str, path: str) -> None:
    response = getattr(anonymous(env), method)(path)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


def test_the_session_endpoint_reports_the_state(env: Env) -> None:
    assert env.client.get("/api/admin/session").json() == {"required": True, "signedIn": True}
    assert anonymous(env).get("/api/admin/session").json() == {"required": True, "signedIn": False}


def test_login_sets_a_hardened_cookie(env: Env) -> None:
    response = anonymous(env).post("/api/admin/login", json={"password": PASSWORD})
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=43200" in cookie
    assert "secure" not in cookie


def test_the_cookie_is_secure_over_https_and_behind_a_proxy(make_env: Callable[..., Env]) -> None:
    env = make_env(trust_proxy="1")
    client = anonymous(env)
    plain = client.post("/api/admin/login", json={"password": PASSWORD})
    assert "secure" not in plain.headers["set-cookie"].lower()
    proxied = client.post("/api/admin/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"})
    assert "secure" in proxied.headers["set-cookie"].lower()


def test_proxy_headers_are_ignored_without_trust_proxy(env: Env) -> None:
    response = anonymous(env).post(
        "/api/admin/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"}
    )
    assert "secure" not in response.headers["set-cookie"].lower()


def test_a_wrong_password_is_refused_and_opens_nothing(env: Env) -> None:
    client = anonymous(env)
    response = client.post("/api/admin/login", json={"password": "wrong"})
    assert response.status_code == 401
    assert response.json()["code"] == "bad_password"
    assert client.get("/api/admin/calls").status_code == 401


@pytest.mark.parametrize("password", ["", PASSWORD + "x", PASSWORD[:-1], PASSWORD.upper()])
def test_close_passwords_are_refused(env: Env, password: str) -> None:
    assert anonymous(env).post("/api/admin/login", json={"password": password}).status_code == 401


def test_five_failures_lock_the_address_even_for_the_right_password(env: Env) -> None:
    client = anonymous(env)
    for _ in range(5):
        assert client.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
    locked = client.post("/api/admin/login", json={"password": PASSWORD})
    assert locked.status_code == 429
    assert locked.json()["code"] == "rate_limited"


def test_a_successful_login_resets_the_failure_count(env: Env) -> None:
    client = anonymous(env)
    for _ in range(4):
        client.post("/api/admin/login", json={"password": "wrong"})
    assert client.post("/api/admin/login", json={"password": PASSWORD}).status_code == 200
    for _ in range(4):
        client.post("/api/admin/login", json={"password": "wrong"})
    assert client.post("/api/admin/login", json={"password": PASSWORD}).status_code == 200


def test_the_lockout_is_per_address_behind_a_proxy(make_env: Callable[..., Env]) -> None:
    env = make_env(trust_proxy="1")
    client = anonymous(env)
    for _ in range(5):
        client.post("/api/admin/login", json={"password": "x"}, headers={"x-forwarded-for": "198.51.100.1"})
    other = client.post("/api/admin/login", json={"password": PASSWORD}, headers={"x-forwarded-for": "198.51.100.2"})
    assert other.status_code == 200


def test_logout_clears_the_session(env: Env) -> None:
    assert env.client.post("/api/admin/logout").status_code == 200
    env.client.cookies.clear()
    assert env.client.get("/api/admin/calls").status_code == 401


@pytest.mark.parametrize("cookie", ["", "garbage", "123.abc", "9999999999.", ".sig", "abc.def", "9999999999.AAAA"])
def test_forged_cookies_are_rejected(env: Env, cookie: str) -> None:
    client = anonymous(env)
    client.cookies.set(SESSION_COOKIE, cookie)
    assert client.get("/api/admin/calls").status_code == 401


def test_a_cookie_signed_with_another_password_is_rejected(make_env: Callable[..., Env]) -> None:
    other = make_env(admin_password="a completely different password")
    cookie = other.client.cookies.get(SESSION_COOKIE) or ""
    client = anonymous(make_env())
    client.cookies.set(SESSION_COOKIE, cookie)
    assert client.get("/api/admin/calls").status_code == 401


def test_a_session_expires_after_twelve_hours(env: Env) -> None:
    clock = FakeClock()
    client = anonymous(env, clock)
    assert client.post("/api/admin/login", json={"password": PASSWORD}).status_code == 200
    assert client.get("/api/admin/calls").status_code == 200
    clock.advance(hours=11, minutes=59)
    assert client.get("/api/admin/calls").status_code == 200
    clock.advance(minutes=2)
    assert client.get("/api/admin/calls").status_code == 401


def test_without_a_password_the_dashboard_is_open(make_env: Callable[..., Env]) -> None:
    env = make_env(admin_password="")
    assert env.client.get("/api/admin/calls").status_code == 200
    assert env.client.get("/api/admin/session").json() == {"required": False, "signedIn": True}
    assert env.client.post("/api/admin/login", json={"password": "anything"}).status_code == 200


def test_login_with_a_body_that_is_not_json_is_a_bad_request(env: Env) -> None:
    response = anonymous(env).post("/api/admin/login", content="nope", headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_input"


def test_login_with_the_wrong_type_is_a_bad_request(env: Env) -> None:
    assert anonymous(env).post("/api/admin/login", json={"password": 12345}).status_code == 400


@pytest.mark.parametrize("path", ["/", "/login", "/healthz", "/api/config", "/static/css/app.css", "/nothing-here"])
def test_every_response_carries_the_security_headers(env: Env, path: str) -> None:
    response = anonymous(env).get(path)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_pages_and_scripts_are_revalidated_so_an_upgrade_never_mixes_versions(env: Env) -> None:
    for path in ("/", "/login", "/static/js/format.js", "/static/css/app.css"):
        assert env.client.get(path).headers["cache-control"] == "no-cache", path


def test_api_answers_are_never_cached(env: Env) -> None:
    assert env.client.get("/api/admin/summary").headers["cache-control"] == "no-store"
    assert anonymous(env).get("/api/config").headers["cache-control"] == "no-store"


def test_the_pages_are_served(env: Env) -> None:
    client = anonymous(env)
    assert "<title>" in client.get("/").text
    assert client.get("/login").status_code == 200
    assert client.get("/healthz").json() == {"ok": True}


@pytest.mark.parametrize(
    "path", ["/static/../models.py", "/static/%2e%2e/models.py", "/static/..%2fconfig.py", "/static/js/../../config.py"]
)
def test_static_files_cannot_escape_their_folder(env: Env, path: str) -> None:
    response = anonymous(env).get(path)
    assert response.status_code == 404
    assert "class Settings" not in response.text


def test_the_public_config_holds_no_secret_and_no_phone_number(env: Env) -> None:
    text = anonymous(env).get("/api/config").text
    for secret in ("test-key", "llm-test-key", "whsec_", FRONT_DESK, PASSWORD):
        assert secret not in text
    assert json.loads(text)["frontDesk"] is True


def test_a_request_body_over_the_limit_is_refused_with_413(env: Env) -> None:
    response = anonymous(env).post(
        "/api/admin/login", content=b"x" * 200_000, headers={"content-type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["code"] == "too_large"


def test_a_streamed_body_over_the_limit_is_refused_with_413(env: Env) -> None:
    def chunks() -> object:
        for _ in range(30):
            yield b"x" * 5_000

    response = anonymous(env).post("/webhooks/sent", content=chunks(), headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_unknown_paths_and_methods_answer_with_json(env: Env) -> None:
    client = anonymous(env)
    assert client.get("/nothing-here").json() == {"error": "Not found."}
    assert client.delete("/healthz").status_code == 405
    assert client.get("/docs").status_code == 404


def test_malformed_percent_encoded_ids_never_cause_a_server_error(env: Env) -> None:
    for path in ("/api/admin/calls/%E0%A4%A", "/api/admin/work-orders/%FF"):
        assert env.client.get(path).status_code in (400, 404)
