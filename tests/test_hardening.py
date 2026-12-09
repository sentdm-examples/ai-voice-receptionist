"""Regression tests for the findings of the security review: admin password, proxy trust, logged parameters, the
session cookie, cross-site requests, browser policy headers and the tenant line prompt."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from receptionist.auth import SESSION_COOKIE
from receptionist.config import ConfigError, Settings, load_settings
from receptionist.db import make_engine
from receptionist.main import create_app
from receptionist.middleware import CONTENT_SECURITY_POLICY

from .conftest import CALLER, Env
from .maintenance import report

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "receptionist"
STATIC = PACKAGE / "static"
GOOD_PASSWORD = "a long enough password"
POSTGRES = "postgresql://user:pass@db.example.com:5432/app"
EVIL = {"origin": "https://evil.example"}


# Item 2: the admin password fails closed.


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "receptionist.example.com", "127.0.0.2"])
@pytest.mark.parametrize("password", ["", "short", "123456789"])
def test_a_short_or_empty_admin_password_is_refused_off_loopback(host: str, password: str) -> None:
    with pytest.raises(ConfigError) as refusal:
        load_settings(host=host, admin_password=password)
    assert "ADMIN_PASSWORD" in str(refusal.value)
    assert "10 characters" in str(refusal.value)


@pytest.mark.parametrize("host", ["0.0.0.0", "receptionist.example.com"])
def test_a_password_of_ten_characters_is_accepted_off_loopback(host: str) -> None:
    assert load_settings(host=host, admin_password="1234567890").admin_password == "1234567890"


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", " LocalHost "])
@pytest.mark.parametrize("password", ["", "short"])
def test_local_development_may_run_without_a_password(host: str, password: str) -> None:
    assert load_settings(host=host, admin_password=password).loopback_only


def test_the_default_host_is_loopback_so_a_plain_local_run_needs_no_password() -> None:
    settings = load_settings()
    assert settings.host == "127.0.0.1"
    assert settings.admin_password == ""


def test_serve_mode_needs_a_password_even_on_loopback() -> None:
    with pytest.raises(ConfigError) as refusal:
        load_settings(voice_mode="serve", host="127.0.0.1")
    assert "ADMIN_PASSWORD" in str(refusal.value)
    assert load_settings(voice_mode="serve", admin_password=GOOD_PASSWORD).serving


def test_vercel_needs_a_password_even_on_loopback() -> None:
    with pytest.raises(ConfigError) as refusal:
        load_settings(vercel="1", database_url=POSTGRES, host="127.0.0.1")
    assert "ADMIN_PASSWORD" in str(refusal.value)
    assert load_settings(vercel="1", database_url=POSTGRES, admin_password=GOOD_PASSWORD).vercel == "1"


def test_the_environment_is_checked_the_same_way(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOST", "0.0.0.0")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("ADMIN_PASSWORD", GOOD_PASSWORD)
    assert load_settings().admin_password == GOOD_PASSWORD


# Item 4: Vercel always has a proxy in front.


@pytest.mark.parametrize(
    ("vercel", "trust_proxy", "hops"),
    [
        ("1", "", 1),
        ("1", "0", 0),
        ("1", "false", 0),
        ("1", "off", 0),
        ("1", "2", 2),
        ("1", "true", 1),
        ("", "", 0),
        ("", "1", 1),
        ("", "0", 0),
    ],
)
def test_trust_proxy_defaults_to_on_on_vercel_and_an_explicit_value_wins(
    vercel: str, trust_proxy: str, hops: int
) -> None:
    settings = Settings(
        _env_file=None,
        vercel=vercel,
        trust_proxy=trust_proxy,
        database_url=POSTGRES,
        admin_password=GOOD_PASSWORD,
    )
    assert settings.proxy_hops == hops


# Item 5: a logged database error never carries the bound values.


@pytest.mark.parametrize(
    "url",
    ["sqlite:///:memory:", "sqlite:///{path}", POSTGRES.replace("postgresql://", "postgresql+psycopg://")],
)
@pytest.mark.parametrize("serverless", [False, True])
def test_every_engine_hides_parameters(url: str, serverless: bool, tmp_path: Path) -> None:
    engine = make_engine(url.format(path=tmp_path / "x.db"), serverless=serverless)
    try:
        assert engine.hide_parameters is True
    finally:
        engine.dispose()


def test_a_database_error_does_not_print_the_values() -> None:
    engine = make_engine("sqlite:///:memory:")
    try:
        with pytest.raises(OperationalError) as caught, engine.connect() as connection:
            connection.execute(text("INSERT INTO nowhere (phone) VALUES (:phone)"), {"phone": CALLER})
        assert CALLER not in str(caught.value)
        assert "[parameters:" not in str(caught.value)
    finally:
        engine.dispose()


# Item 6: a crafted session cookie is a 401, never a 500.


@pytest.mark.parametrize(
    "value",
    [b"\xb2.x", b"\xb9\xb2\xb3.x", b"9" * 5000 + b".x", b"99999999999999999999.x", b"-1.x", b".", b"x", b""],
)
def test_a_crafted_session_cookie_is_unauthorized(env: Env, value: bytes) -> None:
    client = TestClient(create_app(env.settings, state=env.state), raise_server_exceptions=False)
    response = client.get("/api/admin/calls", headers={"cookie": SESSION_COOKIE.encode() + b"=" + value})
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


# Item 7: changes need a same-origin request, and the pages carry a content policy.

CHANGES = [
    ("/api/admin/logout", None),
    ("/api/admin/login", {"password": "x"}),
    ("/api/admin/web-call/token", None),
    ("/api/admin/work-orders/WO-1001/resend-text", None),
    ("/api/admin/work-orders/WO-1001/status", {"status": "resolved"}),
    ("/api/admin/messages/MSG-2001/status", {"status": "handled"}),
]


@pytest.mark.parametrize(("path", "body"), CHANGES)
@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://testserver.evil.example", "null", "http://testserver:81"]
)
def test_a_change_from_another_origin_is_refused(env: Env, path: str, body: object, origin: str) -> None:
    response = env.client.post(path, json=body, headers={"origin": origin})
    assert response.status_code == 403
    assert response.json()["code"] == "cross_origin"


def test_a_refused_change_changes_nothing(env: Env) -> None:
    order = report(env).work_order
    response = env.client.post(
        f"/api/admin/work-orders/{order.ticket}/status", json={"status": "cancelled"}, headers=EVIL
    )
    assert response.status_code == 403
    assert env.state.work_orders.get(order.ticket).status == "open"  # type: ignore[union-attr]
    assert env.client.get("/api/admin/session").json()["signedIn"] is True


def test_a_change_from_the_same_origin_or_with_no_origin_is_allowed(env: Env) -> None:
    order = report(env).work_order
    path = f"/api/admin/work-orders/{order.ticket}/status"
    same = env.client.post(path, json={"status": "in_progress"}, headers={"origin": "http://testserver"})
    assert same.status_code == 200
    none = env.client.post(path, json={"status": "scheduled"})
    assert none.status_code == 200


def test_the_origin_host_is_compared_without_regard_to_case(env: Env) -> None:
    response = env.client.post("/api/admin/logout", headers={"origin": "HTTP://TestServer"})
    assert response.status_code == 200


def test_reads_are_not_checked_for_an_origin(env: Env) -> None:
    assert env.client.get("/api/admin/summary", headers=EVIL).status_code == 200


def test_the_login_from_another_origin_is_refused_before_the_password_is_checked(env: Env) -> None:
    client = TestClient(create_app(env.settings, state=env.state), raise_server_exceptions=False)
    refused = client.post("/api/admin/login", json={"password": env.settings.admin_password}, headers=EVIL)
    assert refused.status_code == 403
    assert client.get("/api/admin/session").json()["signedIn"] is False


@pytest.mark.parametrize("path", ["/", "/login", "/api/config", "/healthz", "/static/css/app.css", "/missing"])
def test_every_response_carries_the_content_security_policy(env: Env, path: str) -> None:
    assert env.client.get(path).headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_the_content_security_policy_is_the_strict_one_widened_only_for_the_browser_call() -> None:
    directives = dict(part.strip().split(" ", 1) for part in CONTENT_SECURITY_POLICY.split(";"))
    assert directives["default-src"] == "'self'"
    assert directives["style-src"] == "'self'"
    assert directives["img-src"] == "'self' data:"
    assert directives["frame-ancestors"] == "'none'"
    assert "script-src" not in directives
    assert "unsafe" not in CONTENT_SECURITY_POLICY
    connect = directives["connect-src"].split()
    assert connect[:2] == ["'self'", "wss:"]
    assert set(connect[2:]) == {"https://api.sent.dm", "https://*.api.sinch.com", "https://rtc.sinch.com"}


def test_the_pages_put_no_style_or_script_in_the_markup() -> None:
    """The policy has no 'unsafe-inline', so a style attribute or an inline script would be blocked."""
    for page in STATIC.glob("*.html"):
        markup = page.read_text()
        assert not re.search(r"\sstyle\s*=", markup), page.name
        assert not re.search(r"\son[a-z]+\s*=", markup), page.name
        assert not re.search(r"<style", markup, re.IGNORECASE), page.name
        for script in re.findall(r"<script\b[^>]*>", markup):
            assert " src=" in script, f"{page.name}: {script}"
        assert "<script>" not in markup


def test_the_scripts_set_no_style_attribute() -> None:
    for script in (STATIC / "js").glob("*.js"):
        code = script.read_text()
        assert not re.search(r"\bstyle\s*:\s*['\"`]", code), script.name
        assert not re.search(r"setAttribute\(\s*['\"]style['\"]", code), script.name
        assert "cssText" not in code, script.name
        assert "innerHTML" not in code, script.name


def test_the_classes_that_replaced_the_inline_styles_exist() -> None:
    css = (STATIC / "css" / "app.css").read_text()
    for name in ("d-2", "d-3", "d-4", "mt-10", "mt-14", "mb-18", "full-height"):
        assert re.search(rf"^\.{name}\s*{{", css, re.MULTILINE), name


def test_the_strict_transport_header_is_sent_over_https_only(env: Env) -> None:
    assert "strict-transport-security" not in env.client.get("/healthz").headers
    secure = TestClient(create_app(env.settings, state=env.state), base_url="https://testserver")
    assert secure.get("/healthz").headers["strict-transport-security"] == "max-age=31536000"


def test_the_strict_transport_header_follows_the_proxy_only_when_it_is_trusted(
    make_env: Callable[..., Env],
) -> None:
    trusting = make_env(trust_proxy="1")
    forwarded = {"x-forwarded-proto": "https"}
    assert trusting.client.get("/healthz", headers=forwarded).headers["strict-transport-security"] == "max-age=31536000"
    assert "strict-transport-security" not in trusting.client.get("/healthz").headers
    ignoring = make_env()
    assert "strict-transport-security" not in ignoring.client.get("/healthz", headers=forwarded).headers


# Item 1: the prompt and the template follow the code.


def test_the_prompt_never_tells_the_model_to_text_another_number() -> None:
    prompt = (PACKAGE / "prompt.txt").read_text()
    assert "caller_id" not in prompt
    assert "read it back" not in prompt
    assert "texted to the number they are calling from and nowhere else" in prompt


def test_the_alert_template_shows_the_caller_id_and_no_number_to_call_back() -> None:
    template = json.loads((PACKAGE / "templates" / "work_order_alert.json").read_text())
    multi = template["definition"]["body"]["multiChannel"]
    assert "call back" not in multi["template"].lower()
    assert "caller ID" in multi["template"]
    assert [variable["name"] for variable in multi["variables"]] == [
        "business_name",
        "ticket_number",
        "unit",
        "category",
        "tenant_name",
        "caller_id",
        "description",
    ]
