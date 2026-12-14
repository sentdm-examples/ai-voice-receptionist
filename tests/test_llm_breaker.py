from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import pytest

from receptionist.breaker import BreakerLLM
from receptionist.llm import Completion, LLMError, Message, ToolSpec
from receptionist.main import build_state
from receptionist.providers import AnthropicChat
from receptionist.readiness import FAIL, _llm_check

from .conftest import CALLER, ON_CALL, ScriptedLLM, World, speak
from .standin import Reply, StandIn

KEY = "sk-test-secret-key"


class ManualClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def standin() -> Iterator[StandIn]:
    server = StandIn().start()
    yield server
    server.stop()


@pytest.mark.anyio
async def test_n_failures_open_breaker_and_open_skips_http(standin: StandIn) -> None:
    standin.on("POST", "/v1/messages", Reply(500, {"error": {"message": "down"}}))
    clock = ManualClock()

    async def no_sleep(_delay: float) -> None:
        return None

    inner = AnthropicChat(
        api_key=KEY,
        model="claude-test",
        base_url=standin.url,
        timeout=5.0,
        max_retries=0,
        sleep=no_sleep,
    )
    breaker = BreakerLLM(inner, failure_threshold=2, cooldown_seconds=30.0, clock=clock)
    try:
        for _ in range(2):
            with pytest.raises(LLMError) as exc:
                await breaker.complete("sys", [Message("user", "hi")], [])
            assert exc.value.kind == "server"

        assert breaker.state == "open"
        sent_before = len(standin.sent("POST", "/v1/messages"))
        assert sent_before == 2

        with pytest.raises(LLMError) as open_exc:
            await breaker.complete("sys", [Message("user", "hi")], [])
        assert open_exc.value.kind == "timeout"
        assert len(standin.sent("POST", "/v1/messages")) == sent_before
    finally:
        await breaker.aclose()


@pytest.mark.anyio
async def test_cooldown_allows_one_probe_under_gather_and_success_closes() -> None:
    clock = ManualClock()
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    calls = 0

    class ProbeLLM:
        async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise LLMError("timeout", "hung")
            probe_started.set()
            await release_probe.wait()
            return Completion(text="back")

        async def aclose(self) -> None:
            return None

    breaker = BreakerLLM(ProbeLLM(), failure_threshold=1, cooldown_seconds=10.0, clock=clock)
    with pytest.raises(LLMError):
        await breaker.complete("sys", [Message("user", "hi")], [])
    state_open: str = breaker.state
    assert state_open == "open"

    clock.advance(10.0)
    state_half: str = breaker.state
    assert state_half == "half_open"

    async def run_probe() -> Any:
        return await breaker.complete("sys", [Message("user", "hi")], [])

    async def run_contender() -> Any:
        await probe_started.wait()
        return await breaker.complete("sys", [Message("user", "hi")], [])

    async def release() -> None:
        await probe_started.wait()
        await asyncio.sleep(0)
        release_probe.set()

    results = await asyncio.gather(run_probe(), run_contender(), release(), return_exceptions=True)
    assert results[0] == Completion(text="back")
    assert isinstance(results[1], LLMError)
    assert calls == 2
    state_closed: str = breaker.state
    assert state_closed == "closed"


@pytest.mark.anyio
async def test_conversation_with_open_breaker_apologizes_and_transfers_without_waiting(
    make_world: Callable[..., World],
) -> None:
    world = make_world()
    clock = ManualClock()
    inner = ScriptedLLM(LLMError("timeout", "hung"))
    breaker = BreakerLLM(inner, failure_threshold=1, cooldown_seconds=30.0, clock=clock)
    with pytest.raises(LLMError):
        await breaker.complete("sys", [Message("user", "trip")], [])
    assert breaker.state == "open"

    state = build_state(world.settings, gateway=world.sms, admin=world.admin, llm=breaker, clock=world.clock)
    try:
        test_world = World(state, world.settings, world.clock, world.sms, world.admin, inner)
        conversation, port = test_world.conversation(CALLER)
        await conversation.start()
        await speak(conversation, "Hi, my kitchen sink is leaking.")

        assert any("trouble on my side" in text for text in port.said)
        assert ("transfer", ON_CALL) in port.events
        assert len(inner.requests) == 1
    finally:
        state.db.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["auth", "bad_request"])
async def test_auth_and_bad_request_do_not_open_breaker(kind: str) -> None:
    clock = ManualClock()
    inner = ScriptedLLM(
        LLMError(kind, "client error"),
        LLMError(kind, "client error"),
        Completion(text="ok"),
    )
    breaker = BreakerLLM(inner, failure_threshold=2, cooldown_seconds=30.0, clock=clock)

    for _ in range(2):
        with pytest.raises(LLMError) as exc:
            await breaker.complete("sys", [Message("user", "hi")], [])
        assert exc.value.kind == kind

    assert breaker.state == "closed"
    assert await breaker.complete("sys", [Message("user", "hi")], []) == Completion(text="ok")


@pytest.mark.anyio
async def test_readiness_check_reports_fail_while_breaker_is_open(make_world: Callable[..., World]) -> None:
    world = make_world()
    clock = ManualClock()
    inner = ScriptedLLM(LLMError("timeout", "hung"))
    breaker = BreakerLLM(inner, failure_threshold=1, cooldown_seconds=30.0, clock=clock)
    with pytest.raises(LLMError):
        await breaker.complete("sys", [Message("user", "trip")], [])

    check = await _llm_check(world.settings, breaker)
    assert check.status == FAIL
    assert "circuit breaker is open" in check.detail
    assert len(inner.requests) == 1


def test_build_state_wires_breaker_settings(make_world: Callable[..., World]) -> None:
    world = make_world(llm_breaker_threshold=5, llm_breaker_cooldown_seconds=45.0)
    state = build_state(world.settings, gateway=world.sms, admin=world.admin, clock=world.clock)
    try:
        assert isinstance(state.llm, BreakerLLM)
        assert state.llm._failure_threshold == 5
        assert state.llm._cooldown_seconds == 45.0
    finally:
        state.db.dispose()


@pytest.mark.anyio
async def test_slow_call_started_before_open_does_not_close_breaker() -> None:
    clock = ManualClock()
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    calls = 0

    class SlowThenOutageLLM:
        async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
            nonlocal calls
            calls += 1
            if calls == 1:
                slow_started.set()
                await release_slow.wait()
                return Completion(text="late")
            raise LLMError("timeout", "outage")

        async def aclose(self) -> None:
            return None

    breaker = BreakerLLM(SlowThenOutageLLM(), failure_threshold=2, cooldown_seconds=30.0, clock=clock)
    slow_task = asyncio.create_task(breaker.complete("sys", [Message("user", "slow")], []))
    await slow_started.wait()

    for _ in range(2):
        with pytest.raises(LLMError):
            await breaker.complete("sys", [Message("user", "fail")], [])
    assert breaker.state == "open"

    release_slow.set()
    assert await slow_task == Completion(text="late")
    assert breaker.state == "open"

    with pytest.raises(LLMError) as open_exc:
        await breaker.complete("sys", [Message("user", "blocked")], [])
    assert open_exc.value.kind == "timeout"
    assert calls == 3


@pytest.mark.anyio
async def test_slow_failure_started_before_open_does_not_extend_cooldown() -> None:
    clock = ManualClock(100.0)
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    calls = 0

    class SlowFailureLLM:
        async def complete(self, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Completion:
            nonlocal calls
            calls += 1
            if calls == 1:
                slow_started.set()
                await release_slow.wait()
                raise LLMError("timeout", "late failure")
            if calls <= 3:
                raise LLMError("timeout", "outage")
            return Completion(text="recovered")

        async def aclose(self) -> None:
            return None

    breaker = BreakerLLM(SlowFailureLLM(), failure_threshold=2, cooldown_seconds=30.0, clock=clock)
    slow_task = asyncio.create_task(breaker.complete("sys", [Message("user", "slow")], []))
    await slow_started.wait()

    for _ in range(2):
        with pytest.raises(LLMError):
            await breaker.complete("sys", [Message("user", "fail")], [])
    assert breaker.state == "open"

    clock.advance(25.0)
    release_slow.set()
    with pytest.raises(LLMError, match="late failure"):
        await slow_task

    clock.advance(5.0)
    state_half: str = breaker.state
    assert state_half == "half_open"
    assert await breaker.complete("sys", [Message("user", "probe")], []) == Completion(text="recovered")
    state_closed: str = breaker.state
    assert state_closed == "closed"
