from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .clock import Clock
from .db import Database
from .models import Appointment, AppointmentUnit, utcnow
from .schedule import (
    UNIT_MINUTES,
    RuleViolation,
    Schedule,
    Service,
    Slot,
    format_date_spoken,
    format_time,
)

UNIT_SECONDS = UNIT_MINUTES * 60
NAME_PUNCTUATION = frozenset(" '-.")
PUNCTUATION_RUN = re.compile(r"[ '\-.]{3,}")
MAX_SEARCH_DAYS = 21


def _plausible_name(name: str) -> bool:
    return (
        2 <= len(name) <= 30
        and name[0].isalpha()
        and sum(char.isalpha() for char in name) >= 2
        and all(
            char.isalpha() or unicodedata.category(char) in ("Mn", "Mc") or char in NAME_PUNCTUATION for char in name
        )
        and not PUNCTUATION_RUN.search(name)
    )


def clean_name(raw: str) -> str:
    """Returns a name that is safe to put into a text message, or raises a rule violation."""
    name = unicodedata.normalize("NFC", raw).replace("\u2019", "'").replace("\u2018", "'")
    name = " ".join(name.split())
    if not _plausible_name(name):
        raise RuleViolation(
            "invalid_name",
            "That name cannot go in a text message. Names are 2 to 30 letters, with spaces, hyphens or apostrophes. "
            "Ask the caller to say or spell it again.",
        )
    return name


def unit_of(moment: datetime) -> int:
    return int(moment.timestamp()) // UNIT_SECONDS


def units_of(start: datetime, end: datetime) -> range:
    return range(unit_of(start), unit_of(end))


@dataclass(frozen=True)
class BookingResult:
    appointment: Appointment
    created: bool


class AppointmentService:
    def __init__(self, db: Database, schedule: Schedule, clock: Clock) -> None:
        self.db = db
        self.schedule = schedule
        self.clock = clock

    def _describe(self, appointment: Appointment) -> str:
        local = self.schedule.local(appointment.starts_at)
        return f"{appointment.service} on {format_date_spoken(local.date())} at {format_time(local)}"

    def _complete_past(self, session: Session, phone: str | None = None) -> None:
        stmt = (
            update(Appointment)
            .where(Appointment.status == "booked", Appointment.ends_at <= self.clock.now())
            .values(status="completed", updated_at=utcnow())
        )
        if phone is not None:
            stmt = stmt.where(Appointment.phone == phone)
        session.execute(stmt)

    def _active(self, session: Session, phone: str, *, lock: bool = False) -> Appointment | None:
        self._complete_past(session, phone)
        stmt = select(Appointment).where(Appointment.phone == phone, Appointment.status == "booked")
        return session.scalar(stmt.with_for_update() if lock else stmt)

    def find_active(self, phone: str) -> Appointment | None:
        with self.db.session() as session:
            found = self._active(session, phone)
            session.commit()
            return found

    def sweep(self) -> int:
        """Marks appointments that already ended as completed. Returns how many changed."""
        with self.db.session() as session:
            before = session.scalars(select(Appointment.id).where(Appointment.status == "booked")).all()
            self._complete_past(session)
            after = session.scalars(select(Appointment.id).where(Appointment.status == "booked")).all()
            session.commit()
            return len(before) - len(after)

    def _occupied(self, session: Session, first: int, last: int) -> set[int]:
        rows = session.scalars(select(AppointmentUnit.unit).where(AppointmentUnit.unit.between(first, last))).all()
        return set(rows)

    def slots(
        self,
        day: date,
        service: Service,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int = 8,
    ) -> list[Slot]:
        """Free start times on `day`, earliest first. `after` and `before` are minutes since local midnight."""
        now = self.clock.now()
        if day > self.schedule.last_day(now):
            return []
        candidates = [
            slot
            for slot in self.schedule.day_slots(day, service)
            if slot.start >= now + self.schedule.min_notice
            and (after is None or self._minute(slot) >= after)
            and (before is None or self._minute(slot) < before)
        ]
        if not candidates:
            return []
        with self.db.session() as session:
            occupied = self._occupied(session, unit_of(candidates[0].start), unit_of(candidates[-1].end))
            session.commit()
        free = [slot for slot in candidates if not occupied.intersection(units_of(slot.start, slot.end))]
        return free[:limit]

    def _minute(self, slot: Slot) -> int:
        local = self.schedule.local(slot.start)
        return local.hour * 60 + local.minute

    def next_open_day(
        self,
        service: Service,
        *,
        from_day: date | None = None,
        after: int | None = None,
        before: int | None = None,
        limit: int = 8,
    ) -> tuple[date, list[Slot]] | None:
        today = self.schedule.today(self.clock.now())
        first = max(today, from_day) if from_day else today
        for offset in range(MAX_SEARCH_DAYS):
            day = first + timedelta(days=offset)
            found = self.slots(day, service, after=after, before=before, limit=limit)
            if found:
                return day, found
        return None

    def book(
        self,
        *,
        phone: str,
        sms_phone: str,
        name: str,
        service: Service,
        start: datetime,
        call_id: str | None = None,
    ) -> BookingResult:
        now = self.clock.now()
        self.schedule.check_bookable(start, service, now)
        end = start + timedelta(minutes=service.minutes)
        appointment = Appointment(
            id=uuid.uuid4().hex[:12],
            phone=phone,
            sms_phone=sms_phone,
            customer_name=clean_name(name),
            service=service.name,
            starts_at=start,
            ends_at=end,
            call_id=call_id,
        )
        with self.db.session() as session:
            existing = self._active(session, phone)
            if existing is not None:
                session.commit()
                return self._repeat(existing, service, start)
            session.add(appointment)
            session.add_all(AppointmentUnit(unit=unit, appointment_id=appointment.id) for unit in units_of(start, end))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = self._active(session, phone)
                session.commit()
                if existing is not None:
                    return self._repeat(existing, service, start)
                raise RuleViolation(
                    "slot_taken", "That time was just taken by someone else. Offer another time from find_slots."
                ) from None
            return BookingResult(appointment, True)

    def _repeat(self, existing: Appointment, service: Service, start: datetime) -> BookingResult:
        if existing.starts_at == start and existing.service == service.name:
            return BookingResult(existing, False)
        raise RuleViolation(
            "has_appointment",
            f"This caller already has an appointment for {self._describe(existing)}. "
            "Only one appointment per phone number is allowed. Offer to reschedule or cancel that one.",
        )

    def reschedule(self, phone: str, start: datetime) -> Appointment:
        now = self.clock.now()
        with self.db.session() as session:
            current = self._active(session, phone, lock=True)
            if current is None:
                session.commit()
                raise RuleViolation("no_appointment", "There is no upcoming appointment for this phone number.")
            minutes = int((current.ends_at - current.starts_at).total_seconds() // 60)
            self.schedule.check_bookable(start, Service(current.service, minutes), now)
            if start == current.starts_at:
                session.commit()
                raise RuleViolation("same_time", "The appointment is already at that time.")
            session.execute(delete(AppointmentUnit).where(AppointmentUnit.appointment_id == current.id))
            end = start + timedelta(minutes=minutes)
            current.starts_at = start
            current.ends_at = end
            current.revision += 1
            current.updated_at = utcnow()
            current.sms_status = "pending"
            current.sms_message_id = None
            current.sms_attempts = 0
            current.sms_status_at = None
            current.sms_reason_code = None
            current.sms_reason = None
            session.add_all(AppointmentUnit(unit=unit, appointment_id=current.id) for unit in units_of(start, end))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise RuleViolation(
                    "slot_taken", "That time was just taken by someone else. Offer another time from find_slots."
                ) from None
            return current

    def cancel(self, phone: str) -> Appointment:
        with self.db.session() as session:
            current = self._active(session, phone, lock=True)
            if current is None:
                session.commit()
                raise RuleViolation("no_appointment", "There is no upcoming appointment for this phone number.")
            session.execute(delete(AppointmentUnit).where(AppointmentUnit.appointment_id == current.id))
            current.status = "cancelled"
            current.cancelled_at = utcnow()
            current.updated_at = utcnow()
            session.commit()
            return current

    def get(self, appointment_id: str) -> Appointment | None:
        with self.db.session() as session:
            return session.get(Appointment, appointment_id)

    def describe(self, appointment: Appointment) -> str:
        return self._describe(appointment)
