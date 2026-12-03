from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from .calllog import CallLog
from .clock import Clock
from .config import Settings
from .conversation import CallEnded, Conversation, Limits, Recorder, SpeechPort
from .llm import LLM
from .phone import is_e164, mask_phone
from .prompt import render_prompt
from .schedule import Schedule
from .tools import CallContext, ToolBox

log = logging.getLogger("receptionist")

BUSY_LINE = "We are very busy at the moment."


@dataclass(frozen=True)
class SessionInfo:
    call_id: str
    session_id: str
    from_number: str | None
    to_number: str | None
    started_at: datetime


class DbRecorder(Recorder):
    def __init__(self, call_log: CallLog, call_id: str) -> None:
        self.call_log = call_log
        self.call_id = call_id

    async def turn(self, speaker: str, text: str) -> None:
        await asyncio.to_thread(self.call_log.add_turn, self.call_id, speaker, text)

    async def outcome(self, outcome: str) -> None:
        await asyncio.to_thread(self.call_log.set_outcome, self.call_id, outcome)


class CallManager:
    """Owns the conversation of every live call. Each call has its own state, and the number of calls is capped."""

    def __init__(
        self,
        *,
        settings: Settings,
        schedule: Schedule,
        toolbox: ToolBox,
        llm: LLM,
        call_log: CallLog,
        clock: Clock,
    ) -> None:
        self.settings = settings
        self.schedule = schedule
        self.toolbox = toolbox
        self.llm = llm
        self.call_log = call_log
        self.clock = clock
        self._calls: dict[str, tuple[Conversation | None, SessionInfo]] = {}

    @property
    def active(self) -> int:
        return sum(1 for conversation, _ in self._calls.values() if conversation is not None)

    def limits(self) -> Limits:
        return Limits(
            max_turns=self.settings.max_turns,
            max_call_seconds=self.settings.conversation_limit_seconds,
            max_utterance_chars=self.settings.max_utterance_chars,
            silence_seconds=self.settings.silence_seconds,
            filler_seconds=self.settings.filler_seconds,
            front_desk=self.settings.front_desk_number or None,
            business_name=self.settings.business_name,
        )

    def build(self, ctx: CallContext, port: SpeechPort, recorder: Recorder | None = None) -> Conversation:
        has_front_desk = bool(self.settings.front_desk_number)
        return Conversation(
            ctx=ctx,
            port=port,
            llm=self.llm,
            tools=self.toolbox,
            prompt=lambda context: render_prompt(
                business_name=self.settings.business_name,
                schedule=self.schedule,
                now=self.clock.now(),
                caller=context.caller,
                has_front_desk=has_front_desk,
            ),
            greeting=self.settings.greeting_text(),
            limits=self.limits(),
            clock=self.clock,
            recorder=recorder,
        )

    async def start(self, port: SpeechPort, info: SessionInfo) -> None:
        caller = info.from_number if info.from_number and is_e164(info.from_number) else None
        log.info("Call %s started from %s.", info.call_id, mask_phone(caller))
        try:
            await asyncio.to_thread(
                self.call_log.session_started, info.call_id, info.session_id, caller, info.to_number, info.started_at
            )
        except Exception:
            log.exception("Could not save the start of call %s.", info.call_id)
        if self.active >= self.settings.max_concurrent_calls:
            self._calls[info.session_id] = (None, info)
            await self._turn_away(port, info)
            return
        conversation = self.build(
            CallContext(call_id=info.call_id, caller=caller), port, DbRecorder(self.call_log, info.call_id)
        )
        self._calls[info.session_id] = (conversation, info)
        await conversation.start()

    async def _turn_away(self, port: SpeechPort, info: SessionInfo) -> None:
        log.warning("Call %s turned away: %s calls are already active.", info.call_id, self.active)
        front_desk = self.settings.front_desk_number
        try:
            if front_desk:
                await self._announce(port, info, f"{BUSY_LINE} Let me put you through to the front desk.")
                if await port.transfer(front_desk):
                    return
            else:
                await self._announce(port, info, f"{BUSY_LINE} Please call back in a few minutes. Goodbye.")
            await port.hangup()
        except CallEnded:
            return

    async def _announce(self, port: SpeechPort, info: SessionInfo, text: str) -> None:
        try:
            await asyncio.to_thread(self.call_log.add_turn, info.call_id, "agent", text)
        except Exception:
            log.warning("Could not save a transcript line for call %s.", info.call_id, exc_info=True)
        await port.say(text)

    async def hear(self, session_id: str, text: str, correction: bool) -> None:
        entry = self._calls.get(session_id)
        if entry is not None and entry[0] is not None:
            await entry[0].hear(text, correction)

    async def end(self, session_id: str, reason: str, duration_ms: int | None = None) -> None:
        entry = self._calls.pop(session_id, None)
        call_id = entry[1].call_id if entry else None
        if entry is not None and entry[0] is not None:
            await entry[0].finish(reason)
        if call_id is not None:
            await self._record_end(call_id, reason, duration_ms)

    async def record_end(self, call_id: str, reason: str, duration_ms: int | None = None) -> None:
        await self._record_end(call_id, reason, duration_ms)

    async def _record_end(self, call_id: str, reason: str, duration_ms: int | None) -> None:
        try:
            await asyncio.to_thread(self.call_log.session_ended, call_id, reason, duration_ms)
        except Exception:
            log.exception("Could not save the end of call %s.", call_id)

    async def lost(self, session_id: str, reason: str = "session_lost") -> None:
        entry = self._calls.get(session_id)
        if entry is not None:
            log.warning("Call %s lost its connection to Sent and could not be resumed.", entry[1].call_id)
        await self.end(session_id, reason)

    async def shutdown(self) -> None:
        for session_id in list(self._calls):
            await self.end(session_id, "shutdown")
