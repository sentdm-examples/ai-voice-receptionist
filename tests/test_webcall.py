from __future__ import annotations

import re
from collections.abc import Callable

from receptionist.sentclient import NumberInfo

from .conftest import AGENT_ID, Env, FakeAdmin, say

CALLBACK = "https://dead.example.com/voice"


def admin_of(env: Env) -> FakeAdmin:
    assert isinstance(env.admin, FakeAdmin)
    return env.admin


def test_the_token_is_plain_text_for_the_bound_number_and_a_fresh_identity(env: Env) -> None:
    first = env.client.post("/api/admin/web-call/token")
    second = env.client.post("/api/admin/web-call/token")
    assert first.status_code == 200
    assert first.headers["content-type"].startswith("text/plain")
    assert first.text == "voice-token-abc"
    minted = [call for call in admin_of(env).calls if call[0] == "mint_voice_token"]
    assert len(minted) == 2
    _, identity, number, ttl = minted[0]
    assert re.fullmatch(r"browser-[A-Za-z0-9_-]+", identity)
    assert identity != minted[1][1]
    assert (number, ttl) == ("+14155550123", 900)
    assert second.status_code == 200


def test_the_status_names_the_number_when_a_call_is_possible(env: Env) -> None:
    assert env.client.get("/api/admin/web-call").json() == {
        "available": True,
        "number": "+14155550123",
        "code": None,
        "reason": None,
    }


def test_no_agent_configured(make_env: Callable[..., Env]) -> None:
    env = make_env(sent_voice_agent_id="")
    body = env.client.get("/api/admin/web-call").json()
    assert (body["available"], body["code"]) == (False, "no_agent")
    assert "agent create" in body["reason"]
    token = env.client.post("/api/admin/web-call/token")
    assert token.status_code == 409
    assert token.json()["code"] == "no_agent"


def test_no_number_bound_to_the_agent(env: Env) -> None:
    admin_of(env).numbers = [NumberInfo("+14155550124", "ACTIVE", None, "none")]
    body = env.client.get("/api/admin/web-call").json()
    assert (body["available"], body["code"], body["number"]) == (False, "no_number", None)
    assert "number bind" in body["reason"]
    assert env.client.post("/api/admin/web-call/token").json()["code"] == "no_number"
    assert not [call for call in admin_of(env).calls if call[0] == "mint_voice_token"]


def test_a_number_with_a_callback_url_is_refused_with_the_reason(env: Env) -> None:
    admin_of(env).numbers = [NumberInfo("+14155550123", "ACTIVE", AGENT_ID, "agent", CALLBACK)]
    body = env.client.get("/api/admin/web-call").json()
    assert (body["available"], body["code"]) == (False, "callback_url")
    assert "callback_timeout" in body["reason"]
    token = env.client.post("/api/admin/web-call/token")
    assert (token.status_code, token.json()["code"]) == (409, "callback_url")


def test_a_bound_number_without_a_callback_url_is_chosen_over_one_with(env: Env) -> None:
    admin_of(env).numbers = [
        NumberInfo("+14155550124", "ACTIVE", AGENT_ID, "agent", CALLBACK),
        NumberInfo("+14155550123", "ACTIVE", AGENT_ID, "agent"),
    ]
    assert env.client.get("/api/admin/web-call").json()["number"] == "+14155550123"


def test_sent_not_reachable_for_the_status_and_the_token(env: Env) -> None:
    admin_of(env).numbers = ConnectionError("down")
    body = env.client.get("/api/admin/web-call").json()
    assert (body["available"], body["code"]) == (False, "sent_unreachable")
    assert env.client.post("/api/admin/web-call/token").json()["code"] == "sent_unreachable"


def test_a_failed_token_request_is_a_bad_gateway(env: Env) -> None:
    admin_of(env).token = RuntimeError("Sent returned no voice token.")
    response = env.client.post("/api/admin/web-call/token")
    assert response.status_code == 502
    assert response.json()["code"] == "sent_unreachable"


def test_token_requests_are_rate_limited(env: Env) -> None:
    statuses = [env.client.post("/api/admin/web-call/token").status_code for _ in range(12)]
    assert statuses[:10] == [200] * 10
    assert statuses[10:] == [429, 429]
    assert env.client.post("/api/admin/web-call/token").json()["code"] == "rate_limited"


def checks(env: Env) -> dict[str, dict[str, str]]:
    body = env.client.get("/api/admin/readiness").json()
    return {c["id"]: c for c in body["checks"]}


def test_readiness_is_ok_for_a_bound_number_without_a_callback_url(make_env: Callable[..., Env]) -> None:
    check = checks(make_env(say("ok")))["browser_call"]
    assert check["status"] == "ok"
    assert "0123" in check["detail"]


def test_readiness_warns_about_a_callback_url_and_says_how_to_fix_it(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    admin_of(env).numbers = [NumberInfo("+14155550123", "ACTIVE", AGENT_ID, "agent", CALLBACK)]
    check = checks(env)["browser_call"]
    assert check["status"] == "warn"
    assert "callback_timeout" in check["detail"]
    assert "callback URL" in check["fix"]


def test_readiness_warns_when_no_number_is_bound(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    admin_of(env).numbers = [NumberInfo("+14155550124", "ACTIVE", None, "none")]
    check = checks(env)["browser_call"]
    assert check["status"] == "warn"
    assert "number bind" in check["fix"]


def test_readiness_skips_the_check_without_an_agent(make_env: Callable[..., Env]) -> None:
    env = make_env(say("ok"))
    admin_of(env).agents = []
    assert checks(env)["browser_call"]["status"] == "skipped"


def test_the_service_worker_is_served_from_the_root_as_javascript(env: Env) -> None:
    response = env.client.get("/sw.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert "addEventListener('push'" in response.text


def test_the_vendored_sdk_and_its_licence_are_served(env: Env) -> None:
    sdk = env.client.get("/static/vendor/sent-voice-client/sent-voice-client.js")
    assert sdk.status_code == 200
    assert "javascript" in sdk.headers["content-type"]
    assert "export{" in sdk.text
    assert "Apache License" in env.client.get("/static/vendor/sent-voice-client/LICENSE").text
    engine = env.client.get("/static/vendor/sent-voice-client/sinch-rtc.js")
    assert engine.status_code == 200


def test_the_admin_page_has_the_browser_call_card(env: Env) -> None:
    page = env.client.get("/").text
    assert "Call from your browser" in page
    for element in ("webcall-number", "webcall-status", "webcall-call", "webcall-hangup"):
        assert f'id="{element}"' in page
    assert env.client.get("/static/js/webcall.js").status_code == 200
