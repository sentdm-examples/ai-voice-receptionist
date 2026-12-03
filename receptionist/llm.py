"""The language model seam: messages in, assistant text and tool calls out."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class ToolResultItem:
    call_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_results: tuple[ToolResultItem, ...] = ()


@dataclass(frozen=True)
class Completion:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()


class LLMError(Exception):
    """The model could not answer. `kind` is one of auth, rate_limit, timeout, server, bad_request, connection,
    invalid_response. The message never contains the API key."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class LLM(Protocol):
    async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion: ...

    async def aclose(self) -> None: ...


def merge_messages(messages: Sequence[Message]) -> list[Message]:
    """Joins neighbours with the same role, because both providers want roles to alternate."""
    merged: list[Message] = []
    for message in messages:
        if merged and merged[-1].role == message.role:
            previous = merged[-1]
            joiner = "\n" if message.role == "user" else " "
            text = joiner.join(part for part in (previous.text, message.text) if part)
            merged[-1] = replace(
                previous,
                text=text,
                tool_calls=previous.tool_calls + message.tool_calls,
                tool_results=previous.tool_results + message.tool_results,
            )
        else:
            merged.append(message)
    return merged
