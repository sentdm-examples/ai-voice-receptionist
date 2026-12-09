from __future__ import annotations

import io
import json
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from receptionist import cli
from receptionist.config import Settings
from receptionist.main import build_state

from .conftest import ScriptedLLM, say
from .sentapi import AGENT_ID, FRONT_DESK, NUMBER, ON_CALL, agent, failure, healthy, number, ok, page, webhook
from .standin import Reply, StandIn

KEY = "sent-cli-test-key"
LLM_KEY = "llm-cli-test-key"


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
        "llm_api_key": LLM_KEY,
        **overrides,
    }
    return Settings(_env_file=None, **values)


def run(
    server: StandIn, *argv: str, capsys: pytest.CaptureFixture[str], llm: Any = None, **overrides: Any
) -> tuple[int, str, str]:
    code = cli.main(list(argv), settings=config(server, **overrides), llm=llm)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_agent_create_sends_the_documented_body_and_saves_the_id(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}, {"name": "joanna"}]}))
    server.on("POST", "/v3/voice/agents", ok(agent(), 201))
    code, out, err = run(server, "agent", "create", capsys=capsys)
    assert (code, err) == (0, "")
    assert server.sent("POST", "/v3/voice/agents")[0].body == {
        "name": "Cedar Court Apartments receptionist",
        "session_type": "text",
        "speech": {"setting": "standard", "voice": "emma", "language": "en-US"},
        "tools": ["hangup", "transfer"],
        "limits": {"max_call_seconds": 600, "max_concurrent_calls": 5},
        "transfer_targets": [{"kind": "number", "value": FRONT_DESK}, {"kind": "number", "value": ON_CALL}],
        "fallback": {"kind": "number", "value": ON_CALL},
    }
    assert f"id: {AGENT_ID}" in out
    assert "number bind" in out
    assert env_file.read_text() == f"SENT_VOICE_AGENT_ID={AGENT_ID}\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert KEY not in out


def test_agent_create_without_a_front_desk_creates_a_hangup_only_agent(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(agent(tools=["hangup"], transfer_targets=[], fallback=None), 201))
    code, out, _ = run(server, "agent", "create", capsys=capsys, front_desk_number="", on_call_number="")
    body = server.sent("POST", "/v3/voice/agents")[0].body
    assert code == 0
    assert body["tools"] == ["hangup"]
    assert "transfer_targets" not in body
    assert "fallback" not in body
    assert "fallback: none" in out


def test_agent_create_refuses_a_second_agent_with_the_same_name(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", [agent()]))
    code, _, err = run(server, "agent", "create", capsys=capsys)
    assert code == 1
    assert f"already exists ({AGENT_ID})" in err
    assert server.sent("POST", "/v3/voice/agents") == []
    assert not env_file.exists()


def test_agent_create_refuses_a_voice_that_sent_does_not_offer(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}, {"name": "joanna"}]}))
    code, _, err = run(server, "agent", "create", capsys=capsys, voice_name="zed")
    assert code == 1
    assert "zed is not in Sent's catalogue" in err
    assert "emma, joanna" in err
    assert server.sent("POST", "/v3/voice/agents") == []


def test_agent_create_still_works_when_the_voice_list_cannot_be_read(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", failure(500, "SERVER_001", "down"))
    server.on("POST", "/v3/voice/agents", ok(agent(), 201))
    assert run(server, "agent", "create", capsys=capsys)[0] == 0


def test_agent_create_in_sandbox_mode_writes_nothing(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", ok(agent(), 202))
    code, out, _ = run(server, "agent", "create", "--sandbox", capsys=capsys)
    assert code == 0
    assert server.sent("POST", "/v3/voice/agents")[0].body["sandbox"] is True
    assert "stored nothing" in out
    assert not env_file.exists()


def test_agent_create_reports_the_account_limit_in_plain_words(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}]}))
    server.on("POST", "/v3/voice/agents", failure(409, "BUSINESS_031", "Limit reached."))
    code, _, err = run(server, "agent", "create", capsys=capsys)
    assert code == 1
    assert "already has as many voice agents as it may" in err
    assert "Traceback" not in err


def test_agent_update_rewrites_the_record_from_the_settings(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on(
        "PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent(limits={"max_call_seconds": 300, "max_concurrent_calls": 2}))
    )
    code, out, _ = run(
        server,
        "agent",
        "update",
        capsys=capsys,
        sent_voice_agent_id=AGENT_ID,
        max_call_seconds=300,
        max_concurrent_calls=2,
    )
    assert code == 0
    body = server.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body
    assert body["limits"] == {"max_call_seconds": 300, "max_concurrent_calls": 2}
    assert "session_type" not in body
    assert "new settings" in out


def test_agent_update_finds_the_agent_by_name_when_no_id_is_set(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", [agent()]))
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    assert run(server, "agent", "update", capsys=capsys)[0] == 0


def test_agent_commands_say_so_when_there_is_no_agent(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    for action in ("update", "show", "delete"):
        code, _, err = run(server, "agent", action, capsys=capsys)
        assert code == 1
        assert "agent create" in err


def test_agent_show_lists_the_agent_and_its_numbers(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("GET", "/v3/channels/voice", ok([number(), number(number="+14155550124", agent_id=None)]))
    code, out, _ = run(server, "agent", "show", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 0
    assert "tools: transfer, hangup" in out
    assert f"transfer targets: {FRONT_DESK}" in out
    assert f"numbers: {NUMBER} (agent)" in out
    assert "+14155550124" not in out
    assert "this app connects in to Sent" in out


def test_agent_delete_needs_confirmation(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    code, _, err = run(server, "agent", "delete", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "--yes" in err
    assert server.sent("DELETE", f"/v3/voice/agents/{AGENT_ID}") == []


def test_agent_delete_removes_the_agent(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("DELETE", f"/v3/voice/agents/{AGENT_ID}", Reply(204, raw=b""))
    code, out, _ = run(server, "agent", "delete", "--yes", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 0
    assert "Deleted the agent" in out


def test_agent_delete_explains_a_conflict_with_a_bound_number(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("DELETE", f"/v3/voice/agents/{AGENT_ID}", failure(409, "CONFLICT_014", "A number routes to it."))
    code, _, err = run(server, "agent", "delete", "--yes", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "number unbind" in err


def test_number_list_prints_every_number(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on(
        "GET", "/v3/channels/voice", ok([number(), number(number="+14155550124", agent_id=None, routes_to="none")])
    )
    code, out, _ = run(server, "number", "list", capsys=capsys)
    assert code == 0
    assert f"{NUMBER}  ACTIVE  routes to agent, agent {AGENT_ID}" in out
    assert "+14155550124  ACTIVE  routes to none, agent none" in out


def test_number_list_points_to_support_when_no_number_has_calls(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/channels/voice", ok([]))
    code, out, _ = run(server, "number", "list", capsys=capsys)
    assert code == 0
    assert "support@sent.dm" in out


def test_number_bind_sends_the_agent_id_and_explains_the_delay(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    server.on("PATCH", f"/v3/channels/voice/{NUMBER}", ok(number(routes_to="agent_pending")))
    code, out, _ = run(server, "number", "bind", "(415) 555-0123", capsys=capsys, sent_voice_agent_id=AGENT_ID)
    assert code == 0
    assert server.sent("PATCH", f"/v3/channels/voice/{NUMBER}")[0].body == {"agent_id": AGENT_ID}
    assert "agent_pending" in out
    assert "about an hour" in out


def test_number_bind_needs_an_agent(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/v3/voice/agents", page("agents", []))
    code, _, err = run(server, "number", "bind", NUMBER, capsys=capsys)
    assert code == 1
    assert "agent create" in err


@pytest.mark.parametrize("bad", ["555 0100", "hello", "+1"])
def test_number_commands_refuse_an_incomplete_number(
    server: StandIn, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    for action in ("bind", "unbind"):
        code, _, err = run(server, "number", action, bad, capsys=capsys)
        assert code == 1
        assert "full international number" in err
    assert server.requests == []


def test_number_unbind_sends_a_null_agent_id(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("PATCH", f"/v3/channels/voice/{NUMBER}", ok(number(agent_id=None, routes_to="none")))
    code, out, _ = run(server, "number", "unbind", NUMBER, capsys=capsys)
    assert code == 0
    assert server.requests[0].body == {"agent_id": None}
    assert "no longer sends its calls to an agent" in out


def test_a_number_command_without_a_number_prints_the_usage(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(server, "number", "bind", capsys=capsys)
    assert code == 2
    assert "Usage:" in err


def test_calls_not_enabled_is_reported_in_plain_words(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/v3/channels/voice", failure(403, "BUSINESS_023", "Voice is off."))
    code, _, err = run(server, "number", "list", capsys=capsys)
    assert code == 1
    assert "Sent refused this request for the account" in err


@pytest.mark.parametrize(
    "argv", [[], ["unknown"], ["agent"], ["agent", "explode"], ["webhook", "register"], ["number", "frob"]]
)
def test_usage_errors_exit_with_code_two(server: StandIn, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    code = cli.main(argv, settings=config(server))
    assert code == 2
    assert server.requests == []
    capsys.readouterr()


def test_a_missing_api_key_stops_the_command_before_any_request(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(server, "agent", "show", capsys=capsys, sent_dm_api_key="")
    assert code == 1
    assert "SENT_DM_API_KEY is not set" in err
    assert server.requests == []


def test_a_rejected_key_is_reported_without_a_traceback(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/v3/channels/voice", failure(401, "AUTH_001", "bad key"))
    code, _, err = run(server, "number", "list", capsys=capsys)
    assert code == 1
    assert err.strip() == "Sent rejected the API key. Check SENT_DM_API_KEY."
    assert KEY not in err


def test_webhook_register_creates_the_webhook_and_saves_the_secret(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/webhooks", page("webhooks", []))
    server.on("POST", "/v3/webhooks", ok({**webhook(), "signing_secret": "whsec_c2VjcmV0$&\\value"}, 201))
    code, out, _ = run(server, "webhook", "register", "https://cedar.example.com/", capsys=capsys)
    assert code == 0
    assert server.sent("POST", "/v3/webhooks")[0].body == {
        "display_name": "AI voice receptionist",
        "endpoint_url": "https://cedar.example.com/webhooks/sent",
        "event_types": ["call", "message"],
    }
    assert env_file.read_text() == "SENT_DM_WEBHOOK_SECRET=whsec_c2VjcmV0$&\\value\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "whsec_" not in out


def test_webhook_register_requires_https(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(server, "webhook", "register", "http://cedar.example.com", capsys=capsys)
    assert code == 1
    assert "must start with https://" in err
    assert server.requests == []


def test_webhook_register_does_not_create_a_duplicate(
    server: StandIn, env_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/webhooks", page("webhooks", [webhook()]))
    code, _, err = run(server, "webhook", "register", "https://cedar.example.com", capsys=capsys)
    assert code == 1
    assert "already exists (wh_1)" in err
    assert server.sent("POST", "/v3/webhooks") == []
    assert not env_file.exists()


def test_webhook_test_asks_sent_to_deliver_a_sample_event(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on(
        "GET",
        "/v3/webhooks",
        page("webhooks", [webhook(id="wh_other", endpoint_url="https://elsewhere.example.com/hook"), webhook()]),
    )
    server.on("POST", "/v3/webhooks/wh_1/test", ok({"success": True, "message": "Test event queued."}))
    code, out, _ = run(server, "webhook", "test", capsys=capsys)
    assert code == 0
    assert server.sent("POST", "/v3/webhooks/wh_1/test")[0].body == {"event_type": "call.completed"}
    assert "Test event queued." in out
    code, _, _ = run(server, "webhook", "test", "--event", "call.failed", capsys=capsys)
    assert server.sent("POST", "/v3/webhooks/wh_1/test")[1].body == {"event_type": "call.failed"}


def test_webhook_test_needs_a_registered_webhook(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    server.on("GET", "/v3/webhooks", page("webhooks", [webhook(is_active=False)]))
    code, _, err = run(server, "webhook", "test", capsys=capsys)
    assert code == 1
    assert "webhook register" in err


def test_templates_creates_what_is_missing_and_reports_the_state(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/templates", page("templates", [{"name": "work_order_update", "status": "APPROVED"}]))
    server.on("POST", "/v3/templates", ok({"name": "x", "status": "PENDING"}, 201))
    code, out, _ = run(server, "templates", capsys=capsys)
    created = [r.body["name"] for r in server.sent("POST", "/v3/templates")]
    assert created == ["work_order_alert", "work_order_confirmation"]
    assert "work_order_confirmation: created, status PENDING" in out
    assert "work_order_update: already exists, skipped" in out
    assert "Status update: work_order_update" in out
    assert "Ticket confirmation: none approved yet" in out
    assert code == 1


def test_templates_summary_counts_the_templates_it_just_created(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/templates", page("templates", [{"name": "unrelated_template", "status": "APPROVED"}]))
    server.on("POST", "/v3/templates", ok({"name": "x", "status": "APPROVED"}, 201))
    code, out, _ = run(server, "templates", capsys=capsys)
    assert "work_order_confirmation: created, status APPROVED" in out
    assert "Ticket confirmation: work_order_confirmation" in out
    assert "Status update: work_order_update" in out
    assert "On-call alert: work_order_alert" in out
    assert code == 0


def test_templates_skips_existing_names_and_fails_when_nothing_is_approved(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on(
        "GET",
        "/v3/templates",
        page(
            "templates",
            [
                {"name": "work_order_confirmation", "status": "PENDING"},
                {"name": "work_order_update", "status": "PENDING"},
                {"name": "work_order_alert", "status": "PENDING"},
            ],
        ),
    )
    code, out, _ = run(server, "templates", capsys=capsys)
    assert server.sent("POST", "/v3/templates") == []
    assert "work_order_confirmation: already exists, skipped" in out
    assert "Ticket confirmation: none approved yet" in out
    assert code == 1


def test_the_template_files_ship_the_parameters_the_service_sends() -> None:
    expected = {
        "work_order_confirmation": ["tenant_name", "business_name", "ticket_number", "unit", "next_step"],
        "work_order_update": ["tenant_name", "business_name", "ticket_number", "unit", "status_text"],
        "work_order_alert": [
            "business_name",
            "ticket_number",
            "unit",
            "category",
            "tenant_name",
            "caller_id",
            "description",
        ],
    }
    for name in expected:
        path = Path(cli.__file__).parent / "templates" / f"{name}.json"
        definition = json.loads(path.read_text())
        multi = definition["definition"]["body"]["multiChannel"]
        variables = multi["variables"]
        assert definition["name"] == name
        assert [v["name"] for v in variables] == expected[name]
        assert definition["category"] == "UTILITY"
        assert [v["id"] for v in variables] == list(range(len(variables)))
        assert all(f"{{{{{i}:variable}}}}" in multi["template"] for i in range(len(variables)))


def checks(out: str) -> dict[str, str]:
    result = {}
    for line in out.splitlines():
        for status in ("OK", "WARN", "FAIL", "SKIPPED"):
            if line.startswith(status + " " * (8 - len(status))):
                label, _, rest = line[8:].partition(": ")
                result[label] = f"{status} {rest}"
    return result


def test_doctor_on_a_ready_account_says_so(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    code, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="whsec_c2VjcmV0",
    )
    results = checks(out)
    assert code == 0
    assert {value.split()[0] for value in results.values()} == {"OK"}
    assert results["Sent API key"].endswith("Sent accepted the key for the account Cedar Court Apartments.")
    assert "Ready for calls." in out
    assert KEY not in out
    assert LLM_KEY not in out


def test_doctor_without_a_key_fails_and_skips_the_rest(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(server, "doctor", capsys=capsys, sent_dm_api_key="", llm_api_key="")
    results = checks(out)
    assert code == 1
    assert results["Sent API key"].startswith("FAIL")
    assert results["Voice agent"].startswith("SKIPPED")
    assert results["Language model"].startswith("FAIL")
    assert server.requests == []


def test_doctor_with_a_rejected_key_fails_once_and_skips_the_rest(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    server.on("GET", "/v3/me", failure(401, "AUTH_001", "bad"))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")))
    results = checks(out)
    assert code == 1
    assert "Sent rejected the API key" in results["Sent API key"]
    assert results["Voice numbers"].startswith("SKIPPED")
    assert len(server.requests) == 1


def test_doctor_explains_that_calls_must_be_enabled_by_sent(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/channels/voice", failure(403, "BUSINESS_023", "Voice is off."))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert results_of(out)["Voice numbers"].startswith("FAIL")
    assert "support@sent.dm" in out


def results_of(out: str) -> dict[str, str]:
    return checks(out)


def test_doctor_with_no_active_number_says_calls_are_not_turned_on(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/channels/voice", ok([]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "No number on this account has calls turned on." in out
    assert "support@sent.dm" in out


def test_doctor_without_an_agent_tells_the_owner_to_create_one(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", []))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")))
    results = checks(out)
    assert code == 1
    assert "No voice agent named Cedar Court Apartments receptionist exists" in results["Voice agent"]
    assert "python -m receptionist.cli agent create" in out
    assert results["Number routes to the agent"].startswith("SKIPPED")


def test_doctor_flags_an_agent_that_sent_would_dial_instead_of_waiting(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [agent(websocket_url="wss://example.com/calls")]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "Sent dials that address and never waits for this app" in out


def test_doctor_flags_an_audio_agent(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [agent(session_type="audio")]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "needs a text agent" in out


def test_doctor_warns_when_the_agent_cannot_transfer_to_the_front_desk(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/voice/agents", page("agents", [agent(tools=["hangup"], transfer_targets=[], fallback=None)]))
    code, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
    )
    assert code == 0
    assert checks(out)["Voice agent"].startswith("WARN")
    assert "agent update" in out


def test_doctor_asks_for_the_agent_id_when_the_agent_exists_but_is_not_configured(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_dm_webhook_secret="s")
    assert code == 0
    assert f"Set SENT_VOICE_AGENT_ID={AGENT_ID}" in out


def test_doctor_fails_when_no_number_routes_to_the_agent(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    server.on("GET", "/v3/channels/voice", ok([number(agent_id=None, routes_to="none")]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "No voice number sends its calls to the agent." in out
    assert "number bind" in out


def test_doctor_warns_while_a_bound_number_is_still_pending(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/channels/voice", ok([number(routes_to="agent_pending")]))
    code, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
    )
    assert code == 0
    assert "still reads agent_pending" in out
    assert "Ready, with warnings." in out


def test_doctor_warns_when_no_webhook_sends_call_events(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    server.on("GET", "/v3/webhooks", page("webhooks", [webhook(event_types=["message"])]))
    code, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
    )
    assert code == 0
    assert checks(out)["Call event webhook"].startswith("WARN")
    assert "webhook register https://your-address" in out


def test_doctor_warns_when_the_signing_secret_is_missing(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 0
    assert "SENT_DM_WEBHOOK_SECRET is not set, so this app rejects its events" in out


def test_doctor_fails_when_no_confirmation_template_is_approved(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on("GET", "/v3/templates", page("templates", [{"name": "work_order_confirmation", "status": "PENDING"}]))
    code, out, _ = run(server, "doctor", capsys=capsys, llm=ScriptedLLM(say("ok")), sent_voice_agent_id=AGENT_ID)
    assert code == 1
    assert "work_order_confirmation is PENDING" in out
    assert "Texts will be blocked." in out


def test_doctor_uses_the_next_template_name_while_the_first_is_pending(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on(
        "GET",
        "/v3/templates",
        page(
            "templates",
            [
                {"name": "my_ticket", "status": "PENDING"},
                {"name": "work_order_confirmation", "status": "APPROVED"},
                {"name": "work_order_update", "status": "APPROVED"},
                {"name": "work_order_alert", "status": "APPROVED"},
            ],
        ),
    )
    _, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
        template_work_order="my_ticket,work_order_confirmation",
    )
    assert "Using work_order_confirmation until my_ticket is approved. It is PENDING." in out


def test_doctor_warns_about_us_registration_when_the_number_is_not_10dlc(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    server.on(
        "GET",
        "/v3/channels",
        ok({"sms": [{"country": "US", "number_type": "LOCAL", "status": "ACTIVE", "numbers": [{"status": "ACTIVE"}]}]}),
    )
    code, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
    )
    assert code == 0
    assert "not 10DLC registered" in out


def test_doctor_warns_when_there_is_no_sms_sender(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    server.on("GET", "/v3/channels", ok({"sms": []}))
    _, out, _ = run(
        server,
        "doctor",
        capsys=capsys,
        llm=ScriptedLLM(say("ok")),
        sent_voice_agent_id=AGENT_ID,
        sent_dm_webhook_secret="s",
    )
    assert "No SMS sender is active" in out


def test_doctor_fails_without_a_language_model_key(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    healthy(server)
    code, out, _ = run(server, "doctor", capsys=capsys, sent_voice_agent_id=AGENT_ID, llm_api_key="")
    assert code == 1
    assert "LLM_API_KEY is not set" in out


def test_doctor_reports_a_language_model_that_refuses_the_key(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    llm_server = StandIn().start()
    try:
        llm_server.on("POST", "/v1/messages", Reply(401, {"error": {"message": "invalid x-api-key"}}))
        code, out, _ = run(
            server,
            "doctor",
            capsys=capsys,
            sent_voice_agent_id=AGENT_ID,
            llm_base_url=llm_server.url,
            llm_api_key=LLM_KEY,
        )
    finally:
        llm_server.stop()
    assert code == 1
    assert "refused the API key (401)" in out
    assert LLM_KEY not in out


def test_doctor_checks_the_language_model_with_a_real_request(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    healthy(server)
    llm_server = StandIn().start()
    try:
        llm_server.on("POST", "/v1/messages", {"content": [{"type": "text", "text": "ok"}]})
        code, out, _ = run(
            server,
            "doctor",
            capsys=capsys,
            sent_voice_agent_id=AGENT_ID,
            llm_base_url=llm_server.url,
            sent_dm_webhook_secret="s",
        )
        assert code == 0
        assert "anthropic model claude-haiku-4-5 answered." in out
        assert llm_server.requests[0].headers["x-api-key"] == LLM_KEY
    finally:
        llm_server.stop()


def test_set_env_value_creates_a_private_file_and_replaces_a_value(tmp_path: Path) -> None:
    path = tmp_path / "env"
    cli.set_env_value("A", "one", path)
    cli.set_env_value("B", "two", path)
    cli.set_env_value("A", "three", path)
    assert path.read_text() == "A=three\nB=two\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_set_env_value_does_not_interpret_dollar_signs_or_backslashes(tmp_path: Path) -> None:
    path = tmp_path / "env"
    path.write_text("SECRET=old\n")
    cli.set_env_value("SECRET", r"a$&b\1\g<0>", path)
    assert path.read_text() == "SECRET=a$&b\\1\\g<0>\n"


def test_set_env_value_adds_a_missing_newline_before_appending(tmp_path: Path) -> None:
    path = tmp_path / "env"
    path.write_text("A=1")
    cli.set_env_value("B", "2", path)
    assert path.read_text() == "A=1\nB=2\n"


def test_chat_runs_the_real_engine_with_a_fake_call_and_prints_the_text_it_would_send(
    server: StandIn, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    llm_server = StandIn().start()

    def reply(content: str | None, *calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        tool_calls = [
            {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (name, args) in enumerate(calls)
        ]
        return {"choices": [{"message": {"content": content, "tool_calls": tool_calls or None}}]}

    issue = {
        "tenant_name": "Maria Lopez",
        "unit": "4B",
        "category": "Pests",
        "description": "Ants in the kitchen",
        "gas_smell": False,
        "carbon_monoxide_alarm": False,
        "water_near_outlets": False,
        "fire_or_smoke": False,
    }
    try:
        llm_server.on(
            "POST",
            "/v1/chat/completions",
            reply("Is there a gas smell or a fire?"),
            reply(None, ("report_issue", issue)),
            reply("Your ticket is logged, Maria. A text is on its way."),
            reply("Goodbye.", ("end_call", {})),
        )
        monkeypatch.setattr("sys.stdin", io.StringIO("There are ants in unit 4B\nNo, none of that\nthat is all\n"))
        code, out, err = run(
            server,
            "chat",
            capsys=capsys,
            llm_provider="openai",
            llm_base_url=llm_server.url + "/v1",
            sent_dm_api_key="",
            sent_dm_webhook_secret="",
        )
    finally:
        llm_server.stop()
    assert code == 0, err
    assert "Chat is a developer tool" in out
    assert "Nothing is sent to Sent" in out
    assert "Receptionist: Thank you for calling Cedar Court Apartments." in out
    assert "Receptionist: Your ticket is logged, Maria. A text is on its way." in out
    assert "[Text to +1 *** *** 0100 with template work_order_confirmation" in out
    assert "'ticket_number'" in out
    assert "[The call would end here.]" in out
    assert server.requests == []
    assert len(llm_server.requests) == 4


def test_chat_needs_a_language_model_key(server: StandIn, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(server, "chat", capsys=capsys, llm_api_key="")
    assert code == 1
    assert "LLM_API_KEY is not set" in err


def test_chat_accepts_a_hidden_caller_and_refuses_a_bad_number(
    server: StandIn, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(server, "chat", "--from", "12345", capsys=capsys)
    assert code == 1
    assert "full international number" in err
    llm_server = StandIn().start()
    try:
        llm_server.on(
            "POST", "/v1/chat/completions", {"choices": [{"message": {"content": "I cannot see your number."}}]}
        )
        monkeypatch.setattr("sys.stdin", io.StringIO("my sink leaks\n"))
        code, out, _ = run(
            server,
            "chat",
            "--from",
            "hidden",
            capsys=capsys,
            llm_provider="openai",
            llm_base_url=llm_server.url + "/v1",
        )
    finally:
        llm_server.stop()
    assert code == 0
    assert "The caller number is hidden." in out
    assert "number is hidden" in llm_server.requests[0].body["messages"][0]["content"]


def test_the_chat_state_is_private_and_in_memory() -> None:
    state = build_state(Settings(_env_file=None, database_url="sqlite:///:memory:"), llm=ScriptedLLM())
    assert state.settings.resolved_database_url == "sqlite:///:memory:"
    state.db.dispose()
