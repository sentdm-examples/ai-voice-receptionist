"""Language model clients for the Anthropic Messages API and for OpenAI compatible chat completions."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from .config import Settings
from .llm import LLM, Completion, LLMError, Message, ToolCall, ToolSpec, merge_messages

log = logging.getLogger("receptionist")

ANTHROPIC_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_BASE_URL = "https://api.openai.com/v1"
MAX_OUTPUT_TOKENS = 400
RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
MAX_RETRY_AFTER_SECONDS = 2.0
ERROR_SNIPPET_CHARS = 200

Sleep = Callable[[float], Awaitable[None]]


def _snippet(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:ERROR_SNIPPET_CHARS]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return str(error["message"])[:ERROR_SNIPPET_CHARS]
    if isinstance(error, str):
        return error[:ERROR_SNIPPET_CHARS]
    return json.dumps(body)[:ERROR_SNIPPET_CHARS]


def _status_error(response: httpx.Response) -> LLMError:
    status = response.status_code
    detail = _snippet(response)
    if status in (401, 403):
        return LLMError("auth", f"The language model refused the API key ({status}).")
    if status == 429:
        return LLMError("rate_limit", "The language model is rate limiting requests (429).")
    if status >= 500 or status in (408, 409):
        return LLMError("server", f"The language model had a server error ({status}).")
    return LLMError("bad_request", f"The language model rejected the request ({status}): {detail}")


class HttpChat:
    """Shared request loop: one total time budget, retries for transient failures and plain error kinds."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float,
        max_retries: int,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._sleep = sleep

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _post(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        attempt = 0
        while True:
            remaining = deadline - loop.time()
            error: LLMError
            retry_after = 0.0
            if remaining <= 0:
                raise LLMError("timeout", f"The language model did not answer within {self.timeout:g} seconds.")
            try:
                response = await self._client.post(url, headers=headers, json=body, timeout=remaining)
            except httpx.TimeoutException:
                raise LLMError(
                    "timeout", f"The language model did not answer within {self.timeout:g} seconds."
                ) from None
            except httpx.HTTPError as exc:
                error = LLMError("connection", f"Could not reach the language model ({type(exc).__name__}).")
            else:
                if response.status_code == 200:
                    try:
                        document = response.json()
                    except ValueError:
                        raise LLMError(
                            "invalid_response", "The language model answered with something that is not JSON."
                        ) from None
                    if not isinstance(document, dict):
                        raise LLMError("invalid_response", "The language model answer was not a JSON object.")
                    return document
                error = _status_error(response)
                if response.status_code not in RETRYABLE_STATUS:
                    raise error
                try:
                    retry_after = min(float(response.headers.get("retry-after", "0")), MAX_RETRY_AFTER_SECONDS)
                except ValueError:
                    retry_after = 0.0
            if attempt >= self.max_retries:
                raise error
            delay = max(retry_after, min(2.0, 0.25 * 2**attempt))
            if deadline - loop.time() <= delay:
                raise error
            log.info("Language model request failed (%s). Retrying in %.2f s.", error.kind, delay)
            await self._sleep(delay)
            attempt += 1


class AnthropicChat(HttpChat):
    def __init__(self, **kwargs: Any) -> None:
        kwargs["base_url"] = kwargs.get("base_url") or ANTHROPIC_BASE_URL
        super().__init__(**kwargs)

    def build_body(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": system,
            "messages": [self._message(message) for message in merge_messages(messages)],
        }
        if tools:
            body["tools"] = [
                {"name": tool.name, "description": tool.description, "input_schema": tool.parameters} for tool in tools
            ]
        return body

    @staticmethod
    def _message(message: Message) -> dict[str, Any]:
        if not message.tool_calls and not message.tool_results:
            return {"role": message.role, "content": message.text}
        blocks: list[dict[str, Any]] = [
            {"type": "tool_result", "tool_use_id": item.call_id, "content": item.content, "is_error": item.is_error}
            for item in message.tool_results
        ]
        if message.text:
            blocks.append({"type": "text", "text": message.text})
        blocks.extend(
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            for call in message.tool_calls
        )
        return {"role": message.role, "content": blocks}

    async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
        document = await self._post(
            f"{self.base_url}/v1/messages",
            {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"},
            self.build_body(system, messages, tools),
        )
        content = document.get("content")
        if not isinstance(content, list):
            raise LLMError("invalid_response", "The language model answer has no content.")
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                arguments = block.get("input")
                calls.append(
                    ToolCall(
                        id=block["id"],
                        name=str(block.get("name") or ""),
                        arguments=arguments if isinstance(arguments, dict) else {},
                        error=None if isinstance(arguments, dict) else "The tool arguments were not an object.",
                    )
                )
        return Completion(text=" ".join(part.strip() for part in texts if part.strip()), tool_calls=tuple(calls))


class OpenAIChat(HttpChat):
    def __init__(self, **kwargs: Any) -> None:
        kwargs["base_url"] = kwargs.get("base_url") or OPENAI_BASE_URL
        super().__init__(**kwargs)

    def build_body(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        wire: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in merge_messages(messages):
            wire.extend(self._messages(message))
        body: dict[str, Any] = {"model": self.model, "max_tokens": MAX_OUTPUT_TOKENS, "messages": wire}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
                }
                for tool in tools
            ]
        return body

    @staticmethod
    def _messages(message: Message) -> list[dict[str, Any]]:
        if message.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": message.text or None}
            if message.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                    }
                    for call in message.tool_calls
                ]
            return [entry]
        wire: list[dict[str, Any]] = [
            {"role": "tool", "tool_call_id": item.call_id, "content": item.content} for item in message.tool_results
        ]
        if message.text:
            wire.append({"role": "user", "content": message.text})
        return wire

    async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
        document = await self._post(
            f"{self.base_url}/chat/completions",
            {"authorization": f"Bearer {self.api_key}", "content-type": "application/json"},
            self.build_body(system, messages, tools),
        )
        choices = document.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        if not isinstance(message, dict):
            raise LLMError("invalid_response", "The language model answer has no message.")
        content = message.get("content")
        calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") if isinstance(raw, dict) else None
            if not isinstance(function, dict) or not isinstance(raw.get("id"), str):
                continue
            calls.append(self._call(raw["id"], str(function.get("name") or ""), function.get("arguments")))
        return Completion(text=content.strip() if isinstance(content, str) else "", tool_calls=tuple(calls))

    @staticmethod
    def _call(call_id: str, name: str, raw: object) -> ToolCall:
        if raw in (None, ""):
            return ToolCall(call_id, name, {})
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            return ToolCall(call_id, name, {}, "The tool arguments were not valid JSON.")
        if not isinstance(arguments, dict):
            return ToolCall(call_id, name, {}, "The tool arguments were not a JSON object.")
        return ToolCall(call_id, name, arguments)


def create_llm(settings: Settings, client: httpx.AsyncClient | None = None, sleep: Sleep = asyncio.sleep) -> LLM:
    common: dict[str, Any] = {
        "api_key": settings.llm_api_key,
        "model": settings.model_name,
        "base_url": settings.llm_base_url,
        "timeout": settings.llm_timeout_seconds,
        "max_retries": settings.llm_max_retries,
        "client": client,
        "sleep": sleep,
    }
    if settings.llm_provider == "anthropic":
        return AnthropicChat(**common)
    return OpenAIChat(**common)
