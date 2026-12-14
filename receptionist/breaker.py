"""Circuit breaker wrapper for LLM calls so provider outages fail fast."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Literal

from .llm import LLM, Completion, LLMError, Message, ToolSpec

OUTAGE_KINDS = frozenset({"timeout", "connection", "server", "rate_limit", "invalid_response"})
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 30.0

BreakerState = Literal["closed", "open", "half_open"]


class BreakerLLM:
    """Wraps an LLM with a closed/open/half_open circuit breaker."""

    def __init__(
        self,
        inner: LLM,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be non-negative")
        self._inner = inner
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._state: BreakerState = "closed"
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False
        self._epoch = 0

    @property
    def state(self) -> BreakerState:
        if (
            self._state == "open"
            and self._opened_at is not None
            and self._clock() - self._opened_at >= self._cooldown_seconds
        ):
            return "half_open"
        return self._state

    async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
        current = self.state
        if current == "open":
            raise LLMError("timeout", "The language model circuit breaker is open.")
        is_probe = False
        if current == "half_open":
            if self._probe_in_flight:
                raise LLMError("timeout", "The language model circuit breaker is probing.")
            self._state = "half_open"
            self._probe_in_flight = True
            is_probe = True

        epoch = self._epoch
        try:
            completion = await self._inner.complete(system, messages, tools)
        except LLMError as error:
            if is_probe:
                self._probe_in_flight = False
            if is_probe or epoch == self._epoch:
                if error.kind in OUTAGE_KINDS:
                    self._failures += 1
                    if is_probe or self._failures >= self._failure_threshold:
                        self._state = "open"
                        self._opened_at = self._clock()
                        self._epoch += 1
                elif is_probe:
                    # An auth or bad_request reply means the provider answered.
                    self._failures = 0
                    self._state = "closed"
                    self._opened_at = None
            raise
        except BaseException:
            if is_probe:
                self._probe_in_flight = False
            raise

        if is_probe:
            self._probe_in_flight = False
        # Ignore stale successes from calls started before the breaker opened.
        if is_probe or epoch == self._epoch:
            self._failures = 0
            self._state = "closed"
            self._opened_at = None
        return completion

    async def aclose(self) -> None:
        await self._inner.aclose()
