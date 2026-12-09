from __future__ import annotations

from collections.abc import Iterator

import pytest
import sent_dm

from receptionist.errors import MissingApiKeyError, explain_exception
from receptionist.sentclient import AgentSpec, SendRequest, SentClient

from .sentapi import AGENT_ID, FRONT_DESK, NUMBER, ON_CALL, agent, failure, number, ok, page, webhook
from .standin import Reply, StandIn

KEY = "sent-test-key-123"
SPEC = AgentSpec(
    name="Cedar Court Apartments receptionist",
    voice="emma",
    language="en-US",
    max_call_seconds=600,
    max_concurrent_calls=5,
    front_desk=FRONT_DESK,
    on_call=ON_CALL,
)


@pytest.fixture
def server() -> Iterator[StandIn]:
    standin = StandIn().start()
    yield standin
    standin.stop()


def client(server: StandIn, **overrides: object) -> SentClient:
    return SentClient(KEY, base_url=server.url, **overrides)  # type: ignore[arg-type]


def test_a_text_is_sent_with_the_template_parameters_and_no_pinned_channel(server: StandIn) -> None:
    server.on("POST", "/v3/messages", ok({"recipients": [{"message_id": "msg_1", "to": "+14155550100"}]}))
    request = SendRequest(
        "+14155550100",
        "work_order_confirmation",
        {
            "tenant_name": "Maria Lopez",
            "business_name": "Cedar Court Apartments",
            "ticket_number": "WO-1001",
            "unit": "4B",
            "next_step": "The office will schedule a visit.",
        },
        "work-order-abc-r1",
    )
    assert client(server).send(request) == "msg_1"
    sent = server.sent("POST", "/v3/messages")[0]
    assert sent.body == {
        "to": ["+14155550100"],
        "template": {"name": "work_order_confirmation", "parameters": request.parameters},
        "sandbox": False,
    }
    assert "channel" not in sent.body
    assert "channels" not in sent.body
    assert sent.headers["x-api-key"] == KEY
    assert sent.headers["idempotency-key"] == "work-order-abc-r1"


def test_sandbox_mode_is_sent_as_sandbox_true(server: StandIn) -> None:
    server.on("POST", "/v3/messages", ok({"recipients": [{"message_id": "msg_1"}]}))
    client(server, sandbox=True).send(SendRequest("+14155550100", "t", {}, "k"))
    assert server.requests[0].body["sandbox"] is True


def test_a_response_without_a_message_id_is_an_error(server: StandIn) -> None:
    server.on("POST", "/v3/messages", ok({"recipients": []}))
    with pytest.raises(RuntimeError, match="without a message id"):
        client(server).send(SendRequest("+14155550100", "t", {}, "k"))


def test_a_missing_api_key_is_reported_before_any_request(server: StandIn) -> None:
    with pytest.raises(MissingApiKeyError):
        SentClient("", base_url=server.url).account_name()
    assert server.requests == []


def test_template_statuses_read_every_page_and_cache_the_result(server: StandIn) -> None:
    server.on(
        "GET",
        "/v3/templates",
        page("templates", [{"name": "a", "status": "APPROVED"}], has_more=True),
        page("templates", [{"name": "b", "status": "PENDING"}]),
    )
    sent = client(server)
    assert sent.template_statuses() == {"a": "APPROVED", "b": "PENDING"}
    assert sent.template_statuses() == {"a": "APPROVED", "b": "PENDING"}
    assert len(server.sent("GET", "/v3/templates")) == 2
    assert server.sent("GET", "/v3/templates")[0].query["page_size"] == ["100"]


def test_create_agent_sends_the_documented_body(server: StandIn) -> None:
    server.on("POST", "/v3/voice/agents", ok(agent(), 201))
    created = client(server).create_agent(SPEC)
    sent = server.sent("POST", "/v3/voice/agents")[0]
    assert sent.body == {
        "name": "Cedar Court Apartments receptionist",
        "session_type": "text",
        "speech": {"setting": "standard", "voice": "emma", "language": "en-US"},
        "tools": ["hangup", "transfer"],
        "limits": {"max_call_seconds": 600, "max_concurrent_calls": 5},
        "transfer_targets": [{"kind": "number", "value": FRONT_DESK}, {"kind": "number", "value": ON_CALL}],
        "fallback": {"kind": "number", "value": ON_CALL},
    }
    assert "websocket_url" not in sent.body
    assert "greeting" not in sent.body
    assert created.id == AGENT_ID
    assert created.transfer_targets == [FRONT_DESK, ON_CALL]
    assert created.fallback == ON_CALL
    assert created.max_concurrent_calls == 5


def test_create_agent_without_a_front_desk_may_only_hang_up(server: StandIn) -> None:
    server.on("POST", "/v3/voice/agents", ok(agent(tools=["hangup"], transfer_targets=[], fallback=None), 201))
    client(server).create_agent(AgentSpec("Receptionist", "emma", "en-US", 600, 5))
    body = server.requests[0].body
    assert body["tools"] == ["hangup"]
    assert "transfer_targets" not in body
    assert "fallback" not in body


def test_create_agent_in_sandbox_mode_sets_the_sandbox_flag(server: StandIn) -> None:
    server.on("POST", "/v3/voice/agents", ok(agent(), 202))
    client(server).create_agent(SPEC, sandbox=True)
    assert server.requests[0].body["sandbox"] is True


def test_update_agent_sends_the_whole_record_but_not_the_session_type(server: StandIn) -> None:
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
    client(server).update_agent(AGENT_ID, SPEC)
    body = server.requests[0].body
    assert "session_type" not in body
    assert body["limits"] == {"max_call_seconds": 600, "max_concurrent_calls": 5}
    assert body["tools"] == ["hangup", "transfer"]
    assert body["transfer_targets"] == [{"kind": "number", "value": FRONT_DESK}, {"kind": "number", "value": ON_CALL}]


def test_update_agent_without_a_front_desk_clears_the_targets_and_the_fallback(server: StandIn) -> None:
    server.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent(tools=["hangup"], transfer_targets=[], fallback=None)))
    client(server).update_agent(AGENT_ID, AgentSpec("Receptionist", "emma", "en-US", 600, 5))
    body = server.requests[0].body
    assert body["transfer_targets"] is None
    assert body["fallback"] is None
    assert body["tools"] == ["hangup"]


def test_delete_agent_calls_the_delete_endpoint(server: StandIn) -> None:
    server.on("DELETE", f"/v3/voice/agents/{AGENT_ID}", Reply(204, raw=b""))
    client(server).delete_agent(AGENT_ID)
    assert server.requests[0].method == "DELETE"


def test_agents_are_read_across_pages(server: StandIn) -> None:
    server.on(
        "GET",
        "/v3/voice/agents",
        page("agents", [agent(id="agent_one", name="One")], has_more=True),
        page("agents", [agent(id="agent_two", name="Two")]),
    )
    assert [a.id for a in client(server).list_agents()] == ["agent_one", "agent_two"]


def test_get_agent_reads_one_agent(server: StandIn) -> None:
    server.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent(websocket_url="wss://example.com/calls")))
    found = client(server).get_agent(AGENT_ID)
    assert found.websocket_url == "wss://example.com/calls"
    assert found.session_type == "text"
    assert found.tools == ["transfer", "hangup"]


def test_binding_a_number_patches_the_voice_channel_with_the_agent_id(server: StandIn) -> None:
    server.on("PATCH", "/v3/channels/voice/+14155550123", ok(number(routes_to="agent_pending")))
    bound = client(server).bind_number(NUMBER, AGENT_ID)
    assert server.requests[0].body == {"agent_id": AGENT_ID}
    assert bound.routes_to == "agent_pending"
    assert bound.agent_id == AGENT_ID


def test_binding_a_number_that_has_no_voice_yet_turns_voice_on_for_it(server: StandIn) -> None:
    server.on("PATCH", "/v3/channels/voice/+14155550123", failure(404, "RESOURCE_013", "Not found."))
    server.on("POST", "/v3/channels/voice", ok(number(routes_to="agent_pending"), 201))
    bound = client(server).bind_number(NUMBER, AGENT_ID)
    assert server.sent("POST", "/v3/channels/voice")[0].body == {"number": NUMBER, "agent_id": AGENT_ID}
    assert bound.number == NUMBER


def test_unbinding_a_number_sends_a_null_agent_id(server: StandIn) -> None:
    server.on("PATCH", "/v3/channels/voice/+14155550123", ok(number(agent_id=None, routes_to="none")))
    unbound = client(server).unbind_number(NUMBER)
    assert server.requests[0].body == {"agent_id": None}
    assert unbound.agent_id is None


def test_voice_numbers_are_listed(server: StandIn) -> None:
    server.on(
        "GET", "/v3/channels/voice", ok([number(), number(number="+14155550124", agent_id=None, routes_to="none")])
    )
    listed = client(server).voice_numbers()
    assert [(n.number, n.routes_to) for n in listed] == [(NUMBER, "agent"), ("+14155550124", "none")]


def test_a_voice_token_is_minted_for_an_identity_and_a_number_without_the_key_in_the_body(server: StandIn) -> None:
    server.on(
        "POST",
        "/v3/voice/tokens",
        ok({"token": "tok_abc", "identity": "browser-1", "number": NUMBER, "expires_at": "2026-12-03T12:15:00Z"}),
    )
    minted = client(server).mint_voice_token("browser-1", NUMBER, 900)
    assert (minted.token, minted.identity, minted.number) == ("tok_abc", "browser-1", NUMBER)
    assert minted.expires_at is not None
    sent = server.sent("POST", "/v3/voice/tokens")[0]
    assert sent.body == {"identity": "browser-1", "number": NUMBER, "ttl": 900}
    assert sent.headers["x-api-key"] == KEY
    assert KEY not in sent.raw.decode()


def test_a_voice_token_response_without_a_token_is_an_error(server: StandIn) -> None:
    server.on("POST", "/v3/voice/tokens", ok({"identity": "browser-1"}))
    with pytest.raises(RuntimeError, match="no voice token"):
        client(server).mint_voice_token("browser-1", NUMBER, 900)


def test_the_voice_catalogue_lists_voice_names(server: StandIn) -> None:
    server.on("GET", "/v3/voice/voices", ok({"voices": [{"name": "emma"}, {"name": "joanna"}], "languages": ["en-US"]}))
    assert client(server).voice_catalogue() == ["emma", "joanna"]


def test_a_webhook_is_created_with_call_and_message_events_and_returns_the_secret(server: StandIn) -> None:
    server.on("POST", "/v3/webhooks", ok({**webhook(), "signing_secret": "whsec_abc"}, 201))
    created, secret = client(server).create_webhook(
        "AI voice receptionist", "https://cedar.example.com/webhooks/sent", ["call", "message"]
    )
    assert server.requests[0].body == {
        "display_name": "AI voice receptionist",
        "endpoint_url": "https://cedar.example.com/webhooks/sent",
        "event_types": ["call", "message"],
    }
    assert secret == "whsec_abc"
    assert created.id == "wh_1"


def test_a_webhook_response_without_a_secret_is_an_error(server: StandIn) -> None:
    server.on("POST", "/v3/webhooks", ok(webhook(), 201))
    with pytest.raises(RuntimeError, match="signing secret"):
        client(server).create_webhook("x", "https://cedar.example.com/webhooks/sent", ["call"])


def test_a_webhook_test_names_the_event_type(server: StandIn) -> None:
    server.on("POST", "/v3/webhooks/wh_1/test", ok({"success": True, "message": "Test event queued."}))
    assert client(server).test_webhook("wh_1", "call.completed") == (True, "Test event queued.")
    assert server.requests[0].body == {"event_type": "call.completed"}


def test_webhooks_are_listed(server: StandIn) -> None:
    server.on("GET", "/v3/webhooks", page("webhooks", [webhook(), webhook(id="wh_2", is_active=False)]))
    assert [(w.id, w.is_active) for w in client(server).list_webhooks()] == [("wh_1", True), ("wh_2", False)]


def test_sms_markets_count_active_numbers(server: StandIn) -> None:
    server.on(
        "GET",
        "/v3/channels",
        ok(
            {
                "sms": [
                    {
                        "country": "us",
                        "number_type": "ten_dlc",
                        "status": "ACTIVE",
                        "numbers": [{"status": "ACTIVE"}, {"status": "PENDING"}],
                    }
                ]
            }
        ),
    )
    markets = client(server).sms_markets()
    assert (markets[0].country, markets[0].number_type, markets[0].active_numbers) == ("US", "TEN_DLC", 1)


def test_a_template_is_created_from_its_definition(server: StandIn) -> None:
    server.on("POST", "/v3/templates", ok({"id": "tpl_1", "name": "work_order_confirmation", "status": "PENDING"}, 201))
    assert client(server).create_template({"name": "work_order_confirmation", "category": "UTILITY"}) == "PENDING"
    assert server.requests[0].body["name"] == "work_order_confirmation"


def test_the_account_name_comes_from_the_me_endpoint(server: StandIn) -> None:
    server.on("GET", "/v3/me", ok({"name": "Cedar Court Apartments"}))
    assert client(server).account_name() == "Cedar Court Apartments"


def test_every_request_carries_the_api_key_header_and_nothing_puts_it_in_the_url(server: StandIn) -> None:
    server.on("GET", "/v3/me", ok({"name": "x"}))
    server.on("GET", "/v3/channels/voice", ok([]))
    sent = client(server)
    sent.account_name()
    sent.voice_numbers()
    assert all(r.headers["x-api-key"] == KEY for r in server.requests)
    assert all(KEY not in r.path and not r.query for r in server.requests)


def test_a_rejected_key_becomes_a_plain_message(server: StandIn) -> None:
    server.on("GET", "/v3/me", failure(401, "AUTH_001", "Invalid key."))
    with pytest.raises(sent_dm.AuthenticationError) as raised:
        client(server).account_name()
    assert explain_exception(raised.value).message == "Sent rejected the API key."


def test_a_server_error_is_retried_once_then_reported(server: StandIn) -> None:
    server.on("GET", "/v3/me", failure(500, "SERVER_001", "Oops."))
    with pytest.raises(sent_dm.InternalServerError):
        client(server).account_name()
    assert len(server.requests) == 2


def test_a_conflict_on_delete_explains_the_next_step(server: StandIn) -> None:
    server.on("DELETE", f"/v3/voice/agents/{AGENT_ID}", failure(409, "CONFLICT_014", "A number routes to it."))
    with pytest.raises(sent_dm.ConflictError) as raised:
        client(server).delete_agent(AGENT_ID)
    explained = explain_exception(raised.value)
    assert "number unbind" in (explained.fix or "")


def test_a_validation_error_lists_every_field(server: StandIn) -> None:
    server.on(
        "POST",
        "/v3/voice/agents",
        failure(
            400,
            "VALIDATION_001",
            "The agent is invalid",
            {"tools[1]": ["Must be one of transfer, hangup."], "name": ["Required."]},
        ),
    )
    with pytest.raises(sent_dm.BadRequestError) as raised:
        client(server).create_agent(SPEC)
    text = explain_exception(raised.value).text()
    assert "tools[1]: Must be one of transfer, hangup." in text
    assert "name: Required." in text
