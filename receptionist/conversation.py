"""The conversation engine: one instance per call, the same code for a real call and for the chat command."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from .clock import Clock
from .llm import LLM, LLMError, Message, ToolCall, ToolResultItem
from .tools import CallContext, ToolBox, ToolOutcome, Transfer

log = logging.getLogger("receptionist")

SPEECH_LIMIT = 900
MARKDOWN = re.compile(r"[*_`#>~|\[\]{}]")
DASHES = re.compile(r"\s*[\u2014\u2013]\s*")
EMPTY_SPEECH = re.compile(r"^[\W_]*$")
SENTENCE_END = re.compile(r"[.!?]\s")


class CallEnded(Exception):
    """The caller or Sent ended the call, so nothing more can be said or done on it."""


class SpeechPort:
    """What the engine needs from a call. The real one wraps a Sent session, the chat command prints."""

    async def say(self, text: str) -> None:
        raise NotImplementedError

    async def clear(self) -> None:
        raise NotImplementedError

    async def transfer(self, number: str) -> bool:
        raise NotImplementedError

    async def hangup(self) -> None:
        raise NotImplementedError


class Recorder:
    """Where the transcript goes. The default keeps nothing."""

    async def turn(self, speaker: str, text: str) -> None:
        return None

    async def outcome(self, outcome: str) -> None:
        return None


@dataclass(frozen=True)
class Limits:
    max_turns: int = 40
    max_call_seconds: int = 600
    max_utterance_chars: int = 500
    silence_seconds: float = 20.0
    filler_seconds: float = 0.0
    max_tool_rounds: int = 6
    front_desk: str | None = None
    fallback_name: str = "the front desk"
    business_name: str = "the office"


@dataclass
class Utterance:
    text: str
    correction: bool = False


@dataclass
class Stats:
    llm_calls: int = 0
    turns: int = 0
    llm_failures: int = 0
    silences: int = 0
    ended_by: str | None = None
    spoken: list[str] = field(default_factory=list)


def speech_clean(text: str) -> str:
    """Removes characters a speech engine reads badly, and shortens a reply that is too long to listen to."""
    text = DASHES.sub(", ", text)
    text = MARKDOWN.sub("", text)
    text = " ".join(text.split())
    if len(text) <= SPEECH_LIMIT:
        return text
    cut = text[:SPEECH_LIMIT]
    ends = [match.end() for match in SENTENCE_END.finditer(cut)]
    return cut[: ends[-1]].strip() if ends else cut.rsplit(" ", 1)[0]


class Conversation:
    def __init__(
        self,
        *,
        ctx: CallContext,
        port: SpeechPort,
        llm: LLM,
        tools: ToolBox,
        prompt: Callable[[CallContext], str],
        greeting: str,
        limits: Limits,
        clock: Clock,
        recorder: Recorder | None = None,
    ) -> None:
        self.ctx = ctx
        self.port = port
        self.llm = llm
        self.tools = tools
        self.prompt = prompt
        self.greeting = greeting
        self.limits = limits
        self.clock = clock
        self.recorder = recorder or Recorder()
        self.stats = Stats()
        self.history: list[Message] = []
        self.started_at = clock.now()
        self.done = False
        self._pending: list[Utterance] = []
        self._arrival = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._tool_task: asyncio.Task[ToolOutcome] | None = None
        self._busy = False
        self._user_index: int | None = None
        self._mutations_at_user = 0
        self._silences = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def start(self) -> None:
        self.history = [Message("user", "The call has connected."), Message("assistant", self.greeting)]
        self._worker = asyncio.create_task(self._run())
        try:
            await self._say(self.greeting)
        except CallEnded:
            await self.finish("call_ended")

    async def hear(self, text: str, correction: bool = False) -> None:
        """Takes one utterance from the caller. It returns at once, so a slow model never blocks the call."""
        if self.done:
            return
        if self._busy or correction:
            with contextlib.suppress(CallEnded):
                await self.port.clear()
        self._idle.clear()
        self._pending.append(Utterance(text, correction))
        self._arrival.set()

    async def wait_idle(self) -> None:
        """Returns once every heard utterance has been answered. The chat command uses it to pace its prompt."""
        while not self.done and not self._idle.is_set():
            await asyncio.sleep(0.01)

    async def finish(self, reason: str) -> None:
        """The call is over. A ticket that is already being written completes, anything else stops."""
        self.done = True
        self.stats.ended_by = self.stats.ended_by or reason
        worker = self._worker
        if worker is not None and worker is not asyncio.current_task():
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        tool = self._tool_task
        if tool is not None and not tool.done():
            with contextlib.suppress(Exception):
                await asyncio.shield(tool)

    async def _run(self) -> None:
        try:
            while not self.done:
                if not self._pending:
                    self._arrival.clear()
                    try:
                        await asyncio.wait_for(self._arrival.wait(), self.limits.silence_seconds)
                    except TimeoutError:
                        await self._silence()
                        continue
                if await self._absorb():
                    await self._respond()
                if not self._pending:
                    self._idle.set()
        except CallEnded:
            self.done = True
            self.stats.ended_by = self.stats.ended_by or "call_ended"
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Call %s stopped because of an unexpected error.", self.ctx.call_id)
            self.done = True
            await self._abandon()

    async def _abandon(self) -> None:
        with contextlib.suppress(Exception):
            await self._leave("Sorry, something went wrong on our side.")

    async def _silence(self) -> None:
        self._silences += 1
        self.stats.silences += 1
        if self._silences == 1:
            await self._say("Are you still there?")
            return
        await self._say("I have not heard anything, so I will end the call. Goodbye.")
        await self._hangup("silence")

    async def _absorb(self) -> bool:
        """Moves waiting utterances into the history. Returns True when there is something to answer."""
        batch, self._pending = self._pending, []
        self._arrival.clear()
        fresh = False
        for item in batch:
            text = " ".join(item.text.split())
            if EMPTY_SPEECH.match(text):
                continue
            if len(text) > self.limits.max_utterance_chars:
                text = (
                    text[: self.limits.max_utterance_chars].rsplit(" ", 1)[0] or text[: self.limits.max_utterance_chars]
                )
            self._silences = 0
            await self._record("caller", text)
            if item.correction and self._user_index is not None:
                self._apply_correction(text)
            else:
                self.stats.turns += 1
                self._user_index = len(self.history)
                self._mutations_at_user = self.ctx.mutations
                self.history.append(Message("user", text))
            fresh = True
        if fresh and self.stats.turns > self.limits.max_turns:
            await self._leave("I am sorry, we have talked for a long time and I have to end the call now.")
            return False
        elapsed = (self.clock.now() - self.started_at).total_seconds()
        if fresh and elapsed >= self.limits.max_call_seconds:
            await self._leave("I am sorry, this call has reached its time limit.")
            return False
        return fresh

    def _apply_correction(self, text: str) -> None:
        index = self._user_index
        assert index is not None
        if self.ctx.mutations == self._mutations_at_user:
            del self.history[index:]
            self.history.append(Message("user", text))
        else:
            self.history.append(
                Message("user", f"The caller's last words were transcribed again. They actually said: {text}")
            )

    async def _respond(self) -> None:
        self._busy = True
        try:
            rounds = 0
            while not self.done:
                if rounds >= self.limits.max_tool_rounds:
                    await self._say("Sorry, I got stuck on that. Could you say it again?")
                    return
                completion = await self._think()
                if completion is None:
                    if self._pending:
                        await self._absorb()
                        continue
                    return
                text, calls = completion
                if text:
                    await self._say(text)
                self.history.append(Message("assistant", text, calls))
                if not calls:
                    if not text:
                        await self._say("Sorry, I did not catch that. Could you say it again?")
                    return
                finished = await self._run_tools(calls, spoke=bool(text))
                if finished:
                    return
                rounds += 1
                if self._pending:
                    await self._absorb()
        finally:
            self._busy = False

    async def _think(self) -> tuple[str, tuple[ToolCall, ...]] | None:
        """Asks the model. Returns None when the caller spoke again first, so the answer would be stale."""
        self.stats.llm_calls += 1
        request = asyncio.ensure_future(self.llm.complete(self.prompt(self.ctx), self.history, self.tools.specs))
        arrival = asyncio.ensure_future(self._wait_arrival())
        try:
            done, _ = await asyncio.wait(
                {request, arrival}, timeout=self.limits.filler_seconds or None, return_when=asyncio.FIRST_COMPLETED
            )
            if not done and self.limits.filler_seconds:
                await self._say("One moment.")
                await asyncio.wait({request, arrival}, return_when=asyncio.FIRST_COMPLETED)
            if not request.done():
                request.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await request
                return None
            completion = request.result()
        except LLMError as error:
            self.stats.llm_failures += 1
            log.warning("Language model failed on call %s: %s", self.ctx.call_id, error.message)
            await self._leave("I am sorry, I am having trouble on my side.")
            self.done = True
            raise CallEnded from None
        finally:
            arrival.cancel()
            for task in (request, arrival):
                if not task.done():
                    task.cancel()
            await asyncio.gather(request, arrival, return_exceptions=True)
        return speech_clean(completion.text), completion.tool_calls

    async def _wait_arrival(self) -> None:
        if self._pending:
            return
        self._arrival.clear()
        await self._arrival.wait()

    async def _run_tools(self, calls: tuple[ToolCall, ...], *, spoke: bool) -> bool:
        results: list[ToolResultItem] = []
        action: str | None = None
        outcomes: list[tuple[ToolCall, ToolOutcome]] = []
        for call in calls:
            self._tool_task = asyncio.ensure_future(self.tools.run(self.ctx, call))
            outcome = await asyncio.shield(self._tool_task)
            outcomes.append((call, outcome))
            await self._record("tool", self._tool_line(call, outcome))
            if outcome.outcome and not outcome.is_error:
                self.ctx.outcome = outcome.outcome
                await self.recorder.outcome(outcome.outcome)
            if outcome.action and action is None:
                action = outcome.action
        if action == "end":
            if not spoke:
                await self._say(f"Thank you for calling {self.limits.business_name}. Goodbye.")
            await self._hangup("agent_hung_up")
            return True
        if action == "transfer":
            request = next(outcome.transfer for _, outcome in outcomes if outcome.action == "transfer")
            if await self._transfer(request):
                return True
        for call, outcome in outcomes:
            text = outcome.text
            is_error = outcome.is_error
            if outcome.action == "transfer":
                failed = outcome.transfer.failed_text if outcome.transfer else ""
                text = failed or "The transfer did not connect. Apologise and carry on helping the caller."
                is_error = True
            elif outcome.action == "end" and action == "transfer":
                text = "The call was not ended because a transfer was attempted."
            results.append(ToolResultItem(call.id, text, is_error))
        self.history.append(Message("user", tool_results=tuple(results)))
        return False

    @staticmethod
    def _tool_line(call: ToolCall, outcome: ToolOutcome) -> str:
        arguments = json.dumps(call.arguments, ensure_ascii=False) if call.arguments else ""
        status = "error" if outcome.is_error else "ok"
        return f"{call.name}({arguments}) {status}: {outcome.text}"[:400]

    async def _transfer(self, request: Transfer | None = None) -> bool:
        """Puts the call through. Without a request that is the fallback number. A request names its own number and
        may say a safety line and do work during the ring, such as sending a text. When the transfer does not
        connect, or the caller leaves while it rings, the request's `on_failure` runs."""
        number = request.number if request else self.limits.front_desk
        if not number:
            return False
        label = request.label if request else self.limits.fallback_name
        try:
            if request is not None and request.say:
                await self._say(request.say)
            await self._record("tool", f"transfer to {label}")
            side = asyncio.ensure_future(request.during()) if request is not None and request.during else None
            try:
                connected = await self.port.transfer(number)
            finally:
                if side is not None:
                    await self._finish_side(side)
        except (CallEnded, asyncio.CancelledError):
            await self._transfer_failed(request)
            self.done = True
            raise
        if connected:
            self.stats.ended_by = "transferred"
            self.ctx.outcome = "transferred"
            await self.recorder.outcome("transferred")
            self.done = True
        else:
            await self._transfer_failed(request)
        return connected

    async def _finish_side(self, side: asyncio.Future[object]) -> None:
        try:
            await asyncio.shield(side)
        except Exception:
            log.exception("Work that ran next to the transfer of call %s failed.", self.ctx.call_id)

    async def _transfer_failed(self, request: Transfer | None) -> None:
        if request is None or request.on_failure is None:
            return
        try:
            await request.on_failure()
        except Exception:
            log.exception("Could not record the failed transfer of call %s.", self.ctx.call_id)

    async def _leave(self, apology: str) -> None:
        """Ends the call politely: hands it to the fallback number when there is one, otherwise says goodbye."""
        if self.limits.front_desk:
            name = self.limits.fallback_name
            await self._say(f"{apology} Let me put you through to {name}.")
            if await self._transfer():
                return
            await self._say(f"I could not reach {name}. Please call back in a few minutes. Goodbye.")
        else:
            await self._say(f"{apology} Please call back in a few minutes. Goodbye.")
        await self._hangup("agent_hung_up")

    async def _hangup(self, reason: str) -> None:
        self.stats.ended_by = reason
        self.done = True
        with contextlib.suppress(CallEnded):
            await self.port.hangup()

    async def _say(self, text: str) -> None:
        text = speech_clean(text)
        if not text:
            return
        self.stats.spoken.append(text)
        await self._record("agent", text)
        await self.port.say(text)

    async def _record(self, speaker: str, text: str) -> None:
        try:
            await self.recorder.turn(speaker, text)
        except Exception:
            log.warning("Could not save a transcript line for call %s.", self.ctx.call_id, exc_info=True)
