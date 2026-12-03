from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from receptionist.config import Settings
from receptionist.llm import Completion, LLMError, Message, ToolCall, ToolResultItem, ToolSpec, merge_messages
from receptionist.providers import AnthropicChat, OpenAIChat, create_llm

from .standin import Reply, StandIn

KEY = "sk-test-secret-key"
TOOLS = [
    ToolSpec(
        "find_slots",
        "List free times.",
        {"type": "object", "properties": {"date": {"type": "string"}}, "required": ["date"]},
    )
]
CONVERSATION = [
    Message("user", "The call has connected."),
    Message("assistant", "Thank you for calling."),
    Message("user", "I need a slot on Thursday"),
    Message("assistant", "Let me look.", (ToolCall("tool_1", "find_slots", {"date": "2026-12-03"}),)),
    Message("user", tool_results=(ToolResultItem("tool_1", "Free times: 09:00", False),)),
]
ANTHROPIC_OK = {"content": [{"type": "text", "text": "I have nine."}], "stop_reason": "end_turn"}
OPENAI_OK = {"choices": [{"message": {"role": "assistant", "content": "I have nine."}}]}


@pytest.fixture
def standin() -> Iterator[StandIn]:
    server = StandIn().start()
    yield server
    server.stop()


class Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def anthropic(standin: StandIn, sleeps: Sleeps | None = None, **overrides: Any) -> AnthropicChat:
    values: dict[str, Any] = {
        "api_key": KEY,
        "model": "claude-test",
        "base_url": standin.url,
        "timeout": 5.0,
        "max_retries": 2,
        "sleep": sleeps or Sleeps(),
        **overrides,
    }
    return AnthropicChat(**values)


def openai(standin: StandIn, sleeps: Sleeps | None = None, **overrides: Any) -> OpenAIChat:
    values: dict[str, Any] = {
        "api_key": KEY,
        "model": "gpt-test",
        "base_url": standin.url + "/v1",
        "timeout": 5.0,
        "max_retries": 2,
        "sleep": sleeps or Sleeps(),
        **overrides,
    }
    return OpenAIChat(**values)


@pytest.mark.anyio
async def test_anthropic_sends_the_documented_request(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", ANTHROPIC_OK)
    completion = await anthropic(standin).complete("You are a receptionist.", CONVERSATION, TOOLS)
    request = standin.sent("POST", "/v1/messages")[0]
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert request.body == {
        "model": "claude-test",
        "max_tokens": 400,
        "system": "You are a receptionist.",
        "messages": [
            {"role": "user", "content": "The call has connected."},
            {"role": "assistant", "content": "Thank you for calling."},
            {"role": "user", "content": "I need a slot on Thursday"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Let me look."},
                    {"type": "tool_use", "id": "tool_1", "name": "find_slots", "input": {"date": "2026-12-03"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tool_1", "content": "Free times: 09:00", "is_error": False}
                ],
            },
        ],
        "tools": [
            {
                "name": "find_slots",
                "description": "List free times.",
                "input_schema": {"type": "object", "properties": {"date": {"type": "string"}}, "required": ["date"]},
            }
        ],
    }
    assert completion == Completion(text="I have nine.")


@pytest.mark.anyio
async def test_anthropic_omits_tools_when_there_are_none(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", ANTHROPIC_OK)
    await anthropic(standin).complete("system", [Message("user", "ping")], [])
    assert "tools" not in standin.requests[0].body


@pytest.mark.anyio
async def test_anthropic_merges_a_tool_result_and_new_speech_into_one_user_turn(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", ANTHROPIC_OK)
    messages = [*CONVERSATION, Message("user", "will I get a text?")]
    await anthropic(standin).complete("system", messages, TOOLS)
    last = standin.requests[0].body["messages"][-1]
    assert last["role"] == "user"
    assert [block["type"] for block in last["content"]] == ["tool_result", "text"]
    assert len(standin.requests[0].body["messages"]) == 5


@pytest.mark.anyio
async def test_anthropic_reads_text_and_tool_use_blocks(standin: StandIn) -> None:
    standin.on(
        "POST",
        "/v1/messages",
        {
            "content": [
                {"type": "text", "text": "One moment."},
                {"type": "tool_use", "id": "tu_1", "name": "find_slots", "input": {"date": "2026-12-03"}},
                {"type": "text", "text": "  Looking.  "},
            ]
        },
    )
    completion = await anthropic(standin).complete("s", [Message("user", "hi")], TOOLS)
    assert completion.text == "One moment. Looking."
    assert completion.tool_calls == (ToolCall("tu_1", "find_slots", {"date": "2026-12-03"}),)


@pytest.mark.anyio
async def test_anthropic_flags_tool_input_that_is_not_an_object(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", {"content": [{"type": "tool_use", "id": "tu_1", "name": "x", "input": "oops"}]})
    completion = await anthropic(standin).complete("s", [Message("user", "hi")], TOOLS)
    assert completion.tool_calls[0].error == "The tool arguments were not an object."


@pytest.mark.anyio
async def test_openai_sends_the_documented_request(standin: StandIn) -> None:
    standin.on("POST", "/v1/chat/completions", OPENAI_OK)
    completion = await openai(standin).complete("You are a receptionist.", CONVERSATION, TOOLS)
    request = standin.sent("POST", "/v1/chat/completions")[0]
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.body == {
        "model": "gpt-test",
        "max_tokens": 400,
        "messages": [
            {"role": "system", "content": "You are a receptionist."},
            {"role": "user", "content": "The call has connected."},
            {"role": "assistant", "content": "Thank you for calling."},
            {"role": "user", "content": "I need a slot on Thursday"},
            {
                "role": "assistant",
                "content": "Let me look.",
                "tool_calls": [
                    {
                        "id": "tool_1",
                        "type": "function",
                        "function": {"name": "find_slots", "arguments": '{"date": "2026-12-03"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tool_1", "content": "Free times: 09:00"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "find_slots",
                    "description": "List free times.",
                    "parameters": {"type": "object", "properties": {"date": {"type": "string"}}, "required": ["date"]},
                },
            }
        ],
    }
    assert completion == Completion(text="I have nine.")


@pytest.mark.anyio
async def test_openai_follows_a_tool_result_with_new_speech_as_a_user_message(standin: StandIn) -> None:
    standin.on("POST", "/v1/chat/completions", OPENAI_OK)
    await openai(standin).complete("s", [*CONVERSATION, Message("user", "will I get a text?")], TOOLS)
    wire = standin.requests[0].body["messages"]
    assert wire[-2]["role"] == "tool"
    assert wire[-1] == {"role": "user", "content": "will I get a text?"}


@pytest.mark.anyio
async def test_an_assistant_turn_with_only_tool_calls_sends_null_content(standin: StandIn) -> None:
    standin.on("POST", "/v1/chat/completions", OPENAI_OK)
    messages = [Message("user", "hi"), Message("assistant", "", (ToolCall("c1", "end_call", {}),))]
    await openai(standin).complete("s", messages, [])
    assert standin.requests[0].body["messages"][2]["content"] is None


@pytest.mark.anyio
async def test_openai_reads_tool_calls_and_parses_json_arguments(standin: StandIn) -> None:
    standin.on(
        "POST",
        "/v1/chat/completions",
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "find_slots", "arguments": '{"date": "2026-12-03"}'},
                            },
                            {"id": "c2", "type": "function", "function": {"name": "end_call", "arguments": ""}},
                        ],
                    }
                }
            ]
        },
    )
    completion = await openai(standin).complete("s", [Message("user", "hi")], TOOLS)
    assert completion.text == ""
    assert completion.tool_calls == (
        ToolCall("c1", "find_slots", {"date": "2026-12-03"}),
        ToolCall("c2", "end_call", {}),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [("{not json", "not valid JSON"), ("[1, 2]", "not a JSON object"), ('"text"', "not a JSON object")],
)
async def test_openai_flags_malformed_tool_arguments(standin: StandIn, arguments: str, message: str) -> None:
    standin.on(
        "POST",
        "/v1/chat/completions",
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [{"id": "c1", "function": {"name": "find_slots", "arguments": arguments}}],
                    }
                }
            ]
        },
    )
    completion = await openai(standin).complete("s", [Message("user", "hi")], TOOLS)
    assert completion.tool_calls[0].arguments == {}
    assert message in (completion.tool_calls[0].error or "")


@pytest.mark.anyio
async def test_openai_compatible_servers_use_the_configured_base_url(standin: StandIn) -> None:
    standin.on("POST", "/openrouter/api/chat/completions", OPENAI_OK)
    client = openai(standin, base_url=standin.url + "/openrouter/api/")
    await client.complete("s", [Message("user", "hi")], [])
    assert standin.requests[0].path == "/openrouter/api/chat/completions"


@pytest.mark.anyio
@pytest.mark.parametrize("make", [anthropic, openai])
@pytest.mark.parametrize(
    ("status", "kind"), [(401, "auth"), (403, "auth"), (400, "bad_request"), (404, "bad_request"), (422, "bad_request")]
)
async def test_client_errors_are_not_retried(
    standin: StandIn, make: Callable[..., Any], status: int, kind: str
) -> None:
    path = "/v1/messages" if make is anthropic else "/v1/chat/completions"
    standin.on("POST", path, Reply(status, {"error": {"message": "nope"}}))
    sleeps = Sleeps()
    with pytest.raises(LLMError) as error:
        await make(standin, sleeps).complete("s", [Message("user", "hi")], [])
    assert error.value.kind == kind
    assert len(standin.requests) == 1
    assert sleeps.delays == []


@pytest.mark.anyio
async def test_a_bad_request_error_carries_the_providers_explanation(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(400, {"error": {"message": "model: unknown model claude-test"}}))
    with pytest.raises(LLMError) as error:
        await anthropic(standin).complete("s", [Message("user", "hi")], [])
    assert "unknown model" in error.value.message


@pytest.mark.anyio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 529])
async def test_transient_errors_are_retried_and_then_succeed(standin: StandIn, status: int) -> None:
    standin.on("POST", "/v1/messages", Reply(status, {"error": {"message": "busy"}}), Reply(status, {}), ANTHROPIC_OK)
    sleeps = Sleeps()
    completion = await anthropic(standin, sleeps).complete("s", [Message("user", "hi")], [])
    assert completion.text == "I have nine."
    assert len(standin.requests) == 3
    assert len(sleeps.delays) == 2


@pytest.mark.anyio
async def test_retries_stop_at_the_configured_limit_with_a_plain_kind(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(429, {"error": {"message": "slow down"}}))
    with pytest.raises(LLMError) as error:
        await anthropic(standin, max_retries=2).complete("s", [Message("user", "hi")], [])
    assert error.value.kind == "rate_limit"
    assert len(standin.requests) == 3


@pytest.mark.anyio
async def test_zero_retries_means_one_attempt(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(503, {}))
    with pytest.raises(LLMError) as error:
        await anthropic(standin, max_retries=0).complete("s", [Message("user", "hi")], [])
    assert error.value.kind == "server"
    assert len(standin.requests) == 1


@pytest.mark.anyio
async def test_retry_after_is_honoured_up_to_two_seconds(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(429, {}, {"retry-after": "30"}), ANTHROPIC_OK)
    sleeps = Sleeps()
    await anthropic(standin, sleeps).complete("s", [Message("user", "hi")], [])
    assert sleeps.delays == [2.0]


@pytest.mark.anyio
async def test_a_slow_answer_times_out_without_a_second_attempt(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(200, ANTHROPIC_OK, delay=1.0))
    with pytest.raises(LLMError) as error:
        await anthropic(standin, timeout=0.2).complete("s", [Message("user", "hi")], [])
    assert error.value.kind == "timeout"
    assert "0.2 seconds" in error.value.message
    assert len(standin.requests) == 1


@pytest.mark.anyio
async def test_the_timeout_covers_the_retries_together(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(503, {}, delay=0.3))
    sleeps = Sleeps()
    with pytest.raises(LLMError):
        await anthropic(standin, sleeps, timeout=0.5, max_retries=5).complete("s", [Message("user", "hi")], [])
    assert len(standin.requests) < 4


@pytest.mark.anyio
async def test_a_refused_connection_is_a_connection_error_and_is_retried() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    sleeps = Sleeps()
    client = AnthropicChat(
        api_key=KEY, model="m", base_url=f"http://127.0.0.1:{port}", timeout=5, max_retries=2, sleep=sleeps
    )
    with pytest.raises(LLMError) as error:
        await client.complete("s", [Message("user", "hi")], [])
    assert error.value.kind == "connection"
    assert len(sleeps.delays) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b""])
async def test_an_answer_that_is_not_a_json_object_is_an_invalid_response(standin: StandIn, raw: bytes) -> None:
    standin.on("POST", "/v1/messages", Reply(200, raw=raw))
    with pytest.raises(LLMError) as error:
        await anthropic(standin).complete("s", [Message("user", "hi")], [])
    assert error.value.kind == "invalid_response"


@pytest.mark.anyio
async def test_answers_without_content_or_choices_are_invalid(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", {"id": "x"})
    standin.on("POST", "/v1/chat/completions", {"choices": []})
    with pytest.raises(LLMError, match="no content"):
        await anthropic(standin).complete("s", [Message("user", "hi")], [])
    with pytest.raises(LLMError, match="no message"):
        await openai(standin).complete("s", [Message("user", "hi")], [])


@pytest.mark.anyio
@pytest.mark.parametrize("make", [anthropic, openai])
async def test_errors_never_contain_the_api_key(standin: StandIn, make: Callable[..., Any]) -> None:
    path = "/v1/messages" if make is anthropic else "/v1/chat/completions"
    for status in (401, 400, 429, 500):
        standin.on("POST", path, Reply(status, {"error": {"message": "bad"}}))
        with pytest.raises(LLMError) as error:
            await make(standin, max_retries=0).complete("s", [Message("user", "hi")], [])
        assert KEY not in error.value.message


def test_adjacent_messages_with_the_same_role_are_merged() -> None:
    merged = merge_messages([Message("user", "a"), Message("user", "b"), Message("assistant", "c")])
    assert [(m.role, m.text) for m in merged] == [("user", "a\nb"), ("assistant", "c")]


def test_merging_keeps_tool_results_with_the_following_speech() -> None:
    result = ToolResultItem("t1", "ok")
    merged = merge_messages([Message("user", tool_results=(result,)), Message("user", "hello")])
    assert len(merged) == 1
    assert merged[0].tool_results == (result,)
    assert merged[0].text == "hello"


def test_the_factory_picks_the_provider_model_and_base_url_from_settings() -> None:
    anthropic_client = create_llm(Settings(_env_file=None, llm_provider="anthropic", llm_api_key="k"))
    assert isinstance(anthropic_client, AnthropicChat)
    assert anthropic_client.base_url == "https://api.anthropic.com"
    assert anthropic_client.model == "claude-haiku-4-5"
    compatible = create_llm(
        Settings(
            _env_file=None,
            llm_provider="openai",
            llm_api_key="k",
            llm_model="mistral-small",
            llm_base_url="http://localhost:11434/v1/",
        )
    )
    assert isinstance(compatible, OpenAIChat)
    assert compatible.base_url == "http://localhost:11434/v1"
    assert compatible.model == "mistral-small"


@pytest.mark.anyio
async def test_a_shared_http_client_is_not_closed_by_the_llm() -> None:
    client = httpx.AsyncClient()
    llm = create_llm(Settings(_env_file=None, llm_api_key="k"), client=client)
    await llm.aclose()
    assert not client.is_closed
    await client.aclose()
