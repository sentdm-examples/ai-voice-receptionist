"""The agent commands and the readiness checks for an agent that Sent dials, against the stand-in Sent server."""

from __future__ import annotations

import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from receptionist import cli
from receptionist.config import Settings
from receptionist.readiness import FAIL, OK, SKIPPED, WARN, check_agent, check_serve_endpoint
from receptionist.sentclient import AgentInfo

from .conftest import ScriptedLLM, say
from .dialer import SIGNING_SECRET
from .sentapi import AGENT_ID, FRONT_DESK, ON_CALL, agent, healthy, ok, page
from .standin import StandIn
from .test_cli import checks

KEY = "sent-cli-test-key"
URL = "wss://cedar.example.com/voice/ws"
OTHER_SECRET = "whsec_" + "b3RoZXItc2VjcmV0LTAxMjM0NTY3ODk="


@pytest.fixture
def server() -> Iterator[StandIn]:
    standin = StandIn().start()
    yield standin
    standin.stop()


@pytest.fixture(autouse=True)
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / ".env"
    monkeypatch.setattr(cli, "ENV_FILE", path)
    return path


def config(server: StandIn, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "sent_dm_api_key": KEY,
        "sent_base_url": server.url,
        "front_desk_number": FRONT_DESK,
        "on_call_number": ON_CALL,
        "llm_api_key": "llm-cli-test-key",
        "admin_password": "a long enough password",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def run(
    server: StandIn, *argv: str, capsys: pytest.CaptureFixture[str], llm: Any = None, **overrides: Any
) -> tuple[int, str, str]:
    code = cli.main(list(argv), settings=config(server, **overrides), llm=llm)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def dialled(**overrides: Any) -> dict[str, Any]:
    return agent(websocket_url=URL, **overrides)


def test_agent_create_with_a_websocket_url_sends_it_and_saves_the_id_and_the_secret_once(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(dialled(signing_secret=SIGNING_SECRET), 201))
    code, out, err = run(server, "agent", "create", "--websocket-url", URL, capsys=capsys)
    assert (code, err) == (0, "")
    assert server.sent("POST", "/v3/voice/agents")[0].body == {
        "name": "Cedar Court Apartments receptionist",
        "session_type": "text",
        "speech": {"setting": "standard", "voice": "emma", "language": "en-US"},
        "tools": ["hangup", "transfer"],
        "limits": {"max_call_seconds": 270, "max_concurrent_calls": 5},
        "transfer_targets": [{"kind": "number", "value": FRONT_DESK}, {"kind": "number", "value": ON_CALL}],
        "fallback": {"kind": "number", "value": ON_CALL},
        "websocket_url": URL,
    }
    assert SIGNING_SECRET not in out + err
    assert "saved to .env as SENT_VOICE_SIGNING_SECRET" in out
    assert "shows it only once" in out
    assert f"Sent dials {URL}" in out
    assert env_file.read_text() == f"SENT_VOICE_AGENT_ID={AGENT_ID}\nSENT_VOICE_SIGNING_SECRET={SIGNING_SECRET}\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert KEY not in out


def test_a_call_limit_that_was_set_is_sent_unchanged_for_a_dialled_agent(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(dialled(signing_secret=SIGNING_SECRET), 201))
    assert run(server, "agent", "create", "--websocket-url", URL, capsys=capsys, max_call_seconds=780)[0] == 0
    assert server.sent("POST", "/v3/voice/agents")[0].body["limits"]["max_call_seconds"] == 780


def test_agent_create_in_sandbox_mode_prints_no_secret_and_writes_no_file(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(dialled(signing_secret=SIGNING_SECRET), 202))
    code, out, _ = run(server, "agent", "create", "--websocket-url", URL, "--sandbox", capsys=capsys)
    assert code == 0
    assert SIGNING_SECRET not in out
    assert not env_file.exists()


def test_agent_create_says_so_when_sent_returns_no_secret(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(dialled(), 201))
    code, out, _ = run(server, "agent", "create", "--websocket-url", URL, capsys=capsys)
    assert code == 0
    assert "agent rotate-secret" in out
    assert env_file.read_text() == f"SENT_VOICE_AGENT_ID={AGENT_ID}\n"


def test_agent_create_without_a_url_still_makes_an_agent_that_dials_in_and_saves_no_secret(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(agent(signing_secret=SIGNING_SECRET), 201))
    code, out, _ = run(server, "agent", "create", capsys=capsys)
    body = server.sent("POST", "/v3/voice/agents")[0].body
    assert code == 0
    assert "websocket_url" not in body
    assert body["limits"]["max_call_seconds"] == 600
    assert SIGNING_SECRET not in out
    assert env_file.read_text() == f"SENT_VOICE_AGENT_ID={AGENT_ID}\n"


@pytest.mark.parametrize(
    "url",
    [
        "ws://cedar.example.com/voice/ws",
        "https://cedar.example.com/voice/ws",
        "wss://cedar.example.com/voice/ws?secret=abc",
        "wss://user:pass@cedar.example.com/voice/ws",
        "wss://localhost/voice/ws",
        "wss://127.0.0.1/voice/ws",
        "",
    ],
)
def test_a_bad_websocket_url_is_refused_before_any_request(
    server: StandIn, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    code, out, err = run(server, "agent", "create", "--websocket-url", url, capsys=capsys)
    assert code == 1
    assert out == ""
    assert err.strip()
    assert "Traceback" not in err
    assert server.requests == []


def test_agent_create_in_serve_mode_needs_a_url(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(server, "agent", "create", capsys=capsys, voice_mode="serve")
    assert code == 1
    assert "--websocket-url" in err
    assert server.requests == []


def test_agent_create_in_serve_mode_uses_the_shorter_default_limit(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(dialled(signing_secret=SIGNING_SECRET), 201))
    assert run(server, "agent", "create", "--websocket-url", URL, capsys=capsys, voice_mode="serve")[0] == 0
    assert server.sent("POST", "/v3/voice/agents")[0].body["limits"]["max_call_seconds"] == 270


def test_both_connection_flags_together_are_refused(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(server, "agent", "update", "--websocket-url", URL, "--connect", capsys=capsys)
    assert code == 1
    assert "not both" in err
    assert server.requests == []


def test_agent_update_can_point_an_agent_at_the_app(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    code, out, _ = run(server, "agent", "update", "--websocket-url", URL, capsys=capsys, sent_voice_agent_id=AGENT_ID)
    body = server.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body
    assert code == 0
    assert body["websocket_url"] == URL
    assert body["limits"]["max_call_seconds"] == 270
    assert "agent rotate-secret" in out


def test_agent_update_stays_quiet_about_the_secret_when_it_is_set(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    code, out, _ = run(
        server,
        "agent",
        "update",
        "--websocket-url",
        URL,
        capsys=capsys,
        sent_voice_agent_id=AGENT_ID,
        sent_voice_signing_secret=SIGNING_SECRET,
    )
    assert code == 0
    assert "rotate-secret" not in out


def test_agent_update_with_connect_clears_the_url_with_an_explicit_null(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    code, _, _ = run(server, "agent", "update", "--connect", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    body = server.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body
    assert code == 0
    assert body["websocket_url"] is None
    assert body["limits"]["max_call_seconds"] == 600


def test_agent_update_leaves_the_url_and_the_shorter_limit_of_a_dialled_agent_alone(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    code, _, _ = run(server, "agent", "update", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    body = server.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body
    assert code == 0
    assert "websocket_url" not in body
    assert body["limits"]["max_call_seconds"] == 270


def test_agent_update_in_connect_mode_without_flags_does_not_touch_the_url_of_a_connect_agent(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    assert run(server, "agent", "update", capsys=capsys, sent_voice_agent_id=AGENT_ID)[0] == 0
    assert "websocket_url" not in server.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body


def test_agent_rotate_secret_saves_the_new_secret_without_printing_it_and_warns_about_the_old_one(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    server.on("POST", f"/v3/voice/agents/{AGENT_ID}/rotate-secret", ok({"signing_secret": OTHER_SECRET}))
    code, out, err = run(server, "agent", "rotate-secret", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 0
    assert OTHER_SECRET not in out + err
    assert "previous secret stopped signing" in out
    assert env_file.read_text() == f"SENT_VOICE_SIGNING_SECRET={OTHER_SECRET}\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_agent_rotate_secret_has_no_sandbox_mode_and_needs_an_agent(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    assert "There is no voice agent yet" in run(server, "agent", "rotate-secret", capsys=capsys)[2]
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    code, _, err = run(server, "agent", "rotate-secret", "--sandbox", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "no sandbox mode" in err
    assert server.sent("POST", f"/v3/voice/agents/{AGENT_ID}/rotate-secret") == []


def test_agent_show_names_the_address_that_sent_dials(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(dialled()))
    server.on("GET", "/v3/channels/voice", ok([]))
    _, out, _ = run(server, "agent", "show", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert f"connects: Sent dials {URL}" in out
    assert SIGNING_SECRET not in out


def serve_settings(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "voice_mode": "serve",
        "admin_password": "a long enough password",
        "sent_voice_agent_id": AGENT_ID,
        "sent_voice_signing_secret": SIGNING_SECRET,
        "sent_dm_webhook_secret": "whsec_c2VjcmV0",
        "public_base_url": "https://cedar.example.com",
    }
    values.update(overrides)
    return values


def test_doctor_in_serve_mode_is_ready_when_the_agent_points_at_this_app(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [dialled()]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), **serve_settings())
    results = checks(out)
    assert code == 0
    assert {value.split()[0] for value in results.values()} == {"OK"}
    assert results["Voice agent"].endswith("is a text agent that Sent dials.")
    assert results["Voice endpoint"].endswith("Sent dials cedar.example.com, which is this app.")
    assert SIGNING_SECRET not in out
    assert server.sent("POST", "/v3/voice/agents") == []


def test_doctor_in_serve_mode_fails_for_an_agent_that_dials_in(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), **serve_settings())
    results = checks(out)
    assert code == 1
    assert "has no websocket_url, so Sent never dials this app" in results["Voice agent"]
    assert "agent update --websocket-url wss://YOUR-HOST/voice/ws" in out
    assert results["Voice endpoint"].startswith("SKIPPED")


def test_doctor_in_serve_mode_fails_without_the_signing_secret(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [dialled()]))
    code, out, _ = run(
        server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), **serve_settings(sent_voice_signing_secret="")
    )
    results = checks(out)
    assert code == 1
    assert results["Voice endpoint"].startswith("FAIL SENT_VOICE_SIGNING_SECRET is not set")
    assert "agent rotate-secret" in out


def test_doctor_in_serve_mode_warns_when_the_agent_dials_another_host(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [agent(websocket_url="wss://old-project.vercel.app/voice/ws")]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), **serve_settings())
    results = checks(out)
    assert code == 0
    assert results["Voice endpoint"].startswith("WARN The agent is dialled at old-project.vercel.app")
    assert "cedar.example.com" in results["Voice endpoint"]
    assert "agent update --websocket-url wss://cedar.example.com/voice/ws" in out


def test_doctor_in_connect_mode_still_flags_an_agent_that_sent_dials_and_names_the_fix(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [dialled()]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "Sent dials that address and never waits for this app" in out
    assert "agent update --connect" in out
    assert "VOICE_MODE=serve" in out
    assert "Voice endpoint" not in out


def info(**overrides: Any) -> AgentInfo:
    values: dict[str, Any] = {
        "id": AGENT_ID,
        "name": "Cedar Court Apartments receptionist",
        "session_type": "text",
        "tools": ["hangup", "transfer"],
        "transfer_targets": [FRONT_DESK],
        "websocket_url": URL,
    }
    values.update(overrides)
    return AgentInfo(**values)


def settings_for(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{"front_desk_number": FRONT_DESK, **serve_settings(), **overrides})


PRODUCTION = {"vercel_project_production_url": "cedar.example.com", "vercel_url": "x-1.vercel.app"}


@pytest.mark.parametrize(
    ("overrides", "agent_url", "status", "fragment"),
    [
        ({}, URL, OK, "which is this app"),
        ({"public_base_url": ""}, URL, OK, "Set PUBLIC_BASE_URL"),
        ({"public_base_url": "", "vercel_url": "cedar.example.com"}, URL, OK, "which is this app"),
        (
            {
                "public_base_url": "",
                "vercel_project_production_url": "cedar.example.com",
                "vercel_url": "x-1.vercel.app",
            },
            URL,
            OK,
            "which is this app",
        ),
        ({}, "wss://other.example.com/voice/ws", WARN, "other.example.com"),
        ({}, "wss://cedar.example.com/calls", WARN, "ends in /calls"),
        ({}, "wss://cedar.example.com", WARN, "ends in /,"),
        ({"sent_voice_signing_secret": ""}, URL, FAIL, "SENT_VOICE_SIGNING_SECRET is not set"),
        ({}, None, SKIPPED, "no websocket_url"),
    ],
)
def test_the_voice_endpoint_check(overrides: dict[str, Any], agent_url: str | None, status: str, fragment: str) -> None:
    found = info(websocket_url=agent_url)
    result = check_serve_endpoint(settings_for(**overrides), found)
    assert (result.id, result.status) == ("voice_endpoint", status)
    assert fragment in result.detail


def test_the_voice_endpoint_check_without_an_agent_is_skipped_unless_the_secret_is_missing() -> None:
    assert check_serve_endpoint(settings_for(), None).status == SKIPPED
    assert check_serve_endpoint(settings_for(sent_voice_signing_secret=""), None).status == FAIL


def test_the_agent_check_in_each_mode() -> None:
    serving_ok, _ = check_agent(settings_for(), [info()])
    assert (serving_ok.status, "Sent dials" in serving_ok.detail) == (OK, True)
    serving_bad, _ = check_agent(settings_for(), [info(websocket_url=None)])
    assert serving_bad.status == FAIL
    connecting_bad, _ = check_agent(settings_for(voice_mode="connect"), [info()])
    assert connecting_bad.status == FAIL
    assert "never waits for this app" in connecting_bad.detail
    connecting_ok, _ = check_agent(settings_for(voice_mode="connect"), [info(websocket_url=None)])
    assert connecting_ok.status == OK
    assert "speaks for" in connecting_ok.detail
