"""The tools the language model may call. Every business rule is enforced here or below, never in the prompt."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from .appointments import AppointmentService
from .clock import Clock
from .llm import ToolCall, ToolSpec
from .models import Appointment
from .phone import is_e164, last_four, normalize_phone, speak_digits
from .schedule import (
    DAY_NAMES,
    RuleViolation,
    Schedule,
    Slot,
    format_date_spoken,
    format_time,
)
from .sms import SmsOutcome, SmsService

log = logging.getLogger("receptionist")

Action = Literal["end", "transfer"]
MAX_TEXTS_PER_CALL = 3
MAX_SLOTS_SHOWN = 8
TIME_TEXT = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m?\.?$|^(\d{1,2}):(\d{2})$", re.IGNORECASE)


class ToolInputError(Exception):
    pass


@dataclass
class CallContext:
    """Everything the tools know about one call. Created per call, so calls never share state."""

    call_id: str
    caller: str | None
    pending_number: str | None = None
    texts_sent: int = 0
    mutations: int = 0
    outcome: str | None = None
    booked: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool = False
    action: Action | None = None
    outcome: str | None = None


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


DATE_FIELD = {"type": "string", "description": "The day as YYYY-MM-DD."}
WEEKDAY_FIELD = {
    "type": "string",
    "description": (
        "Optional. The weekday exactly as the caller said it, for example Tuesday. "
        "The tool refuses the call when this weekday does not match the date."
    ),
}
TIME_FIELD = {"type": "string", "description": "The start time as HH:MM on a 24 hour clock."}
SERVICE_FIELD = {"type": "string", "description": "The service the caller wants, as named in the office services."}

SPECS = {
    "find_slots": ToolSpec(
        "find_slots",
        "List real free start times for a service. Without a date it returns the next day that has free times. "
        "Use after and before to narrow to a part of the day, for example after 12:00 for the afternoon. "
        "Pass weekday as the caller said it when the caller named one.",
        _object(
            {
                "service": SERVICE_FIELD,
                "date": DATE_FIELD,
                "weekday": WEEKDAY_FIELD,
                "after": {"type": "string", "description": "Only start times at or after this HH:MM."},
                "before": {"type": "string", "description": "Only start times before this HH:MM."},
            },
            ["service"],
        ),
    ),
    "book_appointment": ToolSpec(
        "book_appointment",
        "Book the caller into a free time. The confirmation text goes to the number the caller is calling from, "
        "unless confirmation_number is given. A different number is read back to the caller first and the tool "
        "must be called again with the same details after the caller says yes. "
        "Pass weekday as the caller said it when the caller named one. The tool refuses to book when the weekday "
        "and the date do not match.",
        _object(
            {
                "service": SERVICE_FIELD,
                "date": DATE_FIELD,
                "weekday": WEEKDAY_FIELD,
                "time": TIME_FIELD,
                "customer_name": {"type": "string", "description": "The caller's name for the booking."},
                "confirmation_number": {
                    "type": "string",
                    "description": "A different mobile number for the text, such as +14155550100.",
                },
            },
            ["service", "date", "time", "customer_name"],
        ),
    ),
    "find_my_appointment": ToolSpec(
        "find_my_appointment",
        "Look up the upcoming appointment that belongs to the number the caller is calling from.",
        _object({}, []),
    ),
    "reschedule_appointment": ToolSpec(
        "reschedule_appointment",
        "Move the caller's own appointment to a new free time. The service stays the same and a new text is sent. "
        "Pass weekday as the caller said it when the caller named one. The tool refuses to move it when the "
        "weekday and the date do not match.",
        _object({"date": DATE_FIELD, "weekday": WEEKDAY_FIELD, "time": TIME_FIELD}, ["date", "time"]),
    ),
    "cancel_appointment": ToolSpec(
        "cancel_appointment",
        "Cancel the caller's own upcoming appointment. Only call it after the caller has confirmed.",
        _object({}, []),
    ),
    "transfer_to_front_desk": ToolSpec(
        "transfer_to_front_desk",
        "Transfer the call to the front desk when the caller asks for a person or you cannot help. "
        "Say one short sentence first.",
        _object({}, []),
    ),
    "end_call": ToolSpec(
        "end_call",
        "End the call after a short goodbye, when the caller has nothing more to ask.",
        _object({}, []),
    ),
}


def _text(arguments: dict[str, Any], key: str, *, required: bool = True, limit: int = 120) -> str | None:
    value = arguments.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ToolInputError(f"The argument '{key}' is required.")
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"The argument '{key}' must be text.")
    value = value.strip()
    if len(value) > limit:
        raise ToolInputError(f"The argument '{key}' is too long.")
    return value


def _weekday(arguments: dict[str, Any]) -> int | None:
    """The weekday the caller named as 0 for Monday to 6 for Sunday, or None when the model passed none."""
    value = _text(arguments, "weekday", required=False, limit=20)
    if value is None:
        return None
    name = value.lower()
    if name.isascii() and name.isalpha() and len(name) >= 3:
        for index, full in enumerate(DAY_NAMES):
            if full.lower().startswith(name):
                return index
    raise ToolInputError("The argument 'weekday' must be a weekday name such as Tuesday, in letters only.")


def parse_clock(value: str, key: str) -> int:
    match = TIME_TEXT.match(value.strip())
    if not match:
        raise ToolInputError(f"The argument '{key}' must be a time written as HH:MM, for example 14:30.")
    if match.group(4):
        hour, minute = int(match.group(4)), int(match.group(5))
    else:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if not 1 <= hour <= 12:
            raise ToolInputError(f"The argument '{key}' must be a time written as HH:MM, for example 14:30.")
        hour = hour % 12 + (12 if match.group(3).lower() == "p" else 0)
    if hour > 23 or minute > 59:
        raise ToolInputError(f"The argument '{key}' is not a time of day. Use HH:MM between 00:00 and 23:59.")
    return hour * 60 + minute


def _slot_line(slot: Slot, schedule: Schedule) -> str:
    local = schedule.local(slot.start)
    return f"{local:%H:%M} ({format_time(local)})"


class ToolBox:
    def __init__(
        self,
        *,
        appointments: AppointmentService,
        sms: SmsService,
        schedule: Schedule,
        clock: Clock,
        front_desk: str | None,
        default_country: str,
    ) -> None:
        self.appointments = appointments
        self.sms = sms
        self.schedule = schedule
        self.clock = clock
        self.front_desk = front_desk
        self.default_country = default_country
        self._handlers: dict[str, Callable[[CallContext, dict[str, Any]], Awaitable[ToolOutcome]]] = {
            "find_slots": self._find_slots,
            "book_appointment": self._book,
            "find_my_appointment": self._find_mine,
            "reschedule_appointment": self._reschedule,
            "cancel_appointment": self._cancel,
            "transfer_to_front_desk": self._transfer,
            "end_call": self._end,
        }

    @property
    def specs(self) -> list[ToolSpec]:
        return [spec for name, spec in SPECS.items() if name != "transfer_to_front_desk" or self.front_desk]

    async def run(self, ctx: CallContext, call: ToolCall) -> ToolOutcome:
        handler = self._handlers.get(call.name)
        if handler is None or (call.name == "transfer_to_front_desk" and not self.front_desk):
            names = ", ".join(spec.name for spec in self.specs)
            return ToolOutcome(f"There is no tool called '{call.name}'. The tools are {names}.", True)
        if call.error:
            return ToolOutcome(
                f"The arguments for {call.name} could not be read. {call.error} Call it again with a JSON object.",
                True,
            )
        try:
            return await handler(ctx, call.arguments)
        except ToolInputError as error:
            return ToolOutcome(f"{error} Check the arguments and call {call.name} again.", True)
        except RuleViolation as violation:
            return ToolOutcome(violation.message, True)
        except Exception:
            log.exception("Tool %s failed for call %s.", call.name, ctx.call_id)
            return ToolOutcome(
                "The tool failed because of a problem on our side. Apologise to the caller and offer the front desk.",
                True,
            )

    def _today(self) -> date:
        return self.schedule.today(self.clock.now())

    def _parse_day(self, arguments: dict[str, Any], key: str = "date", *, required: bool = True) -> date | None:
        weekday = _weekday(arguments)
        value = _text(arguments, key, required=required, limit=20)
        if value is None:
            if weekday is not None:
                raise ToolInputError(f"The argument 'weekday' needs a date. Pass the date as {key} too.")
            return None
        try:
            if len(value) != 10:
                raise ValueError
            day = date.fromisoformat(value)
        except ValueError:
            raise ToolInputError(
                f"The argument '{key}' must be a real date written as YYYY-MM-DD. Today is {self._today().isoformat()}."
            ) from None
        if weekday is not None and day.weekday() != weekday:
            named = DAY_NAMES[weekday]
            following = day + timedelta(days=(weekday - day.weekday()) % 7)
            raise RuleViolation(
                "weekday_mismatch",
                f"Nothing was changed. {format_date_spoken(day)} ({day.isoformat()}) is a {DAY_NAMES[day.weekday()]}, "
                f"not a {named}. Ask the caller to confirm whether they mean {format_date_spoken(day)} or the "
                f"{named} that follows it, {format_date_spoken(following)} ({following.isoformat()}), "
                "then call the tool again with the date and weekday that go together.",
            )
        return day

    def _start(self, arguments: dict[str, Any]) -> datetime:
        day = self._parse_day(arguments)
        assert day is not None
        minute = parse_clock(_text(arguments, "time", limit=20) or "", "time")
        naive = datetime.combine(day, time(minute // 60, minute % 60))
        moment = naive.replace(tzinfo=self.schedule.tz).astimezone(self.clock.now().tzinfo)
        if moment.astimezone(self.schedule.tz).replace(tzinfo=None) != naive:
            raise RuleViolation("no_such_time", "That time does not exist on that day because the clocks change.")
        return moment

    def _need_caller(self, ctx: CallContext) -> str:
        if not ctx.caller:
            raise RuleViolation(
                "anonymous_caller",
                "The caller's number is hidden, so this cannot be done. Explain that, and offer the front desk.",
            )
        return ctx.caller

    async def _find_slots(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        service = self.schedule.find_service(_text(arguments, "service") or "")
        day = self._parse_day(arguments, required=False)
        after = parse_clock(a, "after") if (a := _text(arguments, "after", required=False, limit=20)) else None
        before = parse_clock(b, "before") if (b := _text(arguments, "before", required=False, limit=20)) else None
        now = self.clock.now()
        today = self._today()
        if day is not None and day < today:
            raise RuleViolation("past", f"That date is in the past. Today is {today.isoformat()}.")
        if day is not None:
            reason = self.schedule.closed_reason(day)
            if reason:
                return await self._with_next(service, f"{reason} ", day, after, before)
            if day > self.schedule.last_day(now):
                raise RuleViolation(
                    "too_far",
                    f"We only book {self.schedule.max_booking_days} days ahead, "
                    f"up to {format_date_spoken(self.schedule.last_day(now))}.",
                )
            slots = await asyncio.to_thread(self.appointments.slots, day, service, after=after, before=before, limit=99)
            if not slots:
                return await self._with_next(
                    service, f"There are no free times for {service.name} on that day. ", day, after, before
                )
            return ToolOutcome(self._slots_text(service.name, service.minutes, day, slots))
        found = await asyncio.to_thread(self.appointments.next_open_day, service, after=after, before=before, limit=99)
        if found is None:
            return ToolOutcome(f"There are no free times for {service.name} in the next three weeks.")
        return ToolOutcome(self._slots_text(service.name, service.minutes, found[0], found[1]))

    async def _with_next(
        self, service: Any, prefix: str, day: date, after: int | None, before: int | None
    ) -> ToolOutcome:
        found = await asyncio.to_thread(
            self.appointments.next_open_day,
            service,
            from_day=day + timedelta(days=1),
            after=after,
            before=before,
            limit=99,
        )
        if found is None:
            return ToolOutcome(f"{prefix}There are no free times in the next three weeks.")
        return ToolOutcome(
            prefix
            + self._slots_text(service.name, service.minutes, found[0], found[1], lead="The next day with free times")
        )

    def _slots_text(self, name: str, minutes: int, day: date, slots: list[Slot], lead: str = "Free times") -> str:
        shown = slots[:MAX_SLOTS_SHOWN]
        more = f" Showing the first {len(shown)} of {len(slots)}." if len(slots) > len(shown) else ""
        times = ", ".join(_slot_line(slot, self.schedule) for slot in shown)
        return (
            f"{lead} for {name} ({minutes} minutes) on {format_date_spoken(day)} "
            f"({day.isoformat()}): {times}.{more} Offer at most three of them."
        )

    def _describe(self, appointment: Appointment) -> str:
        return self.appointments.describe(appointment)

    def _text_note(self, ctx: CallContext, appointment: Appointment, outcome: SmsOutcome) -> str:
        other = appointment.sms_phone != appointment.phone
        where = (
            f"the number ending in {last_four(appointment.sms_phone)}"
            if other
            else "the number the caller is calling from"
        )
        if outcome.ok:
            return f"A text with the details is on its way to {where}."
        return (
            "The text could not be sent. Tell the caller the appointment is booked but the text did not go through, "
            "and that the front desk can confirm it. Do not offer to cancel the booking."
        )

    async def _send_text(self, ctx: CallContext, appointment: Appointment) -> SmsOutcome:
        if ctx.texts_sent >= MAX_TEXTS_PER_CALL:
            return SmsOutcome(False, "The limit of texts for one call was reached.", skipped=True)
        ctx.texts_sent += 1
        return await asyncio.to_thread(self.sms.send, appointment.id)

    async def _book(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        caller = self._need_caller(ctx)
        service = self.schedule.find_service(_text(arguments, "service") or "")
        start = self._start(arguments)
        name = _text(arguments, "customer_name", limit=60) or ""
        sms_phone = caller
        requested = _text(arguments, "confirmation_number", required=False, limit=40)
        if requested:
            number = normalize_phone(requested, self.default_country)
            if number is None or not is_e164(number):
                ctx.pending_number = None
                raise RuleViolation(
                    "invalid_number",
                    "That is not a complete mobile number. Ask the caller for the country code and every digit again.",
                )
            if number != caller:
                if ctx.pending_number != number:
                    ctx.pending_number = number
                    return ToolOutcome(
                        "Not booked yet. Read this number back to the caller one digit at a time and ask if it is "
                        f"right: {speak_digits(number)}. If the caller says yes, call book_appointment again with "
                        "the same details. If not, ask for the number again."
                    )
                sms_phone = number
        result = await asyncio.to_thread(
            self.appointments.book,
            phone=caller,
            sms_phone=sms_phone,
            name=name,
            service=service,
            start=start,
            call_id=ctx.call_id,
        )
        appointment = result.appointment
        ctx.pending_number = None
        if not result.created:
            return ToolOutcome(
                f"This caller is already booked for {self._describe(appointment)} under the name "
                f"{appointment.customer_name}. No second booking or text was made.",
                outcome="booked",
            )
        ctx.mutations += 1
        ctx.booked.append(appointment.id)
        outcome = await self._send_text(ctx, appointment)
        return ToolOutcome(
            f"Booked: {self._describe(appointment)} for {appointment.customer_name}. "
            f"{self._text_note(ctx, appointment, outcome)}",
            outcome="booked",
        )

    async def _find_mine(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        caller = self._need_caller(ctx)
        found = await asyncio.to_thread(self.appointments.find_active, caller)
        if found is None:
            return ToolOutcome("There is no upcoming appointment for the number the caller is calling from.")
        return ToolOutcome(f"The caller has {self._describe(found)} under the name {found.customer_name}.")

    async def _reschedule(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        caller = self._need_caller(ctx)
        start = self._start(arguments)
        moved = await asyncio.to_thread(self.appointments.reschedule, caller, start)
        ctx.mutations += 1
        outcome = await self._send_text(ctx, moved)
        return ToolOutcome(
            f"Moved: the appointment is now {self._describe(moved)}. {self._text_note(ctx, moved, outcome)}",
            outcome="rescheduled",
        )

    async def _cancel(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        caller = self._need_caller(ctx)
        cancelled = await asyncio.to_thread(self.appointments.cancel, caller)
        ctx.mutations += 1
        return ToolOutcome(f"Cancelled: {self._describe(cancelled)}.", outcome="cancelled")

    async def _transfer(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome("Transferring the call to the front desk.", action="transfer")

    async def _end(self, ctx: CallContext, arguments: dict[str, Any]) -> ToolOutcome:
        return ToolOutcome("The call is ending.", action="end")
