"""Work orders: the maintenance requests that the tenant line logs.

The rules that protect a caller or the office live here or in tools.py, never in the prompt.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, case, func, select, text, update
from sqlalchemy.orm import Session

from .clock import Clock
from .config import DEFAULT_MAX_TICKETS_PER_NUMBER_PER_HOUR
from .db import Database
from .models import TICKET_OFFSET, WorkOrder
from .phone import is_e164
from .schedule import RuleViolation, Schedule, TriageRule, format_date_short, format_time

STATUSES = ("open", "in_progress", "scheduled", "resolved", "cancelled")
OPEN_STATUSES = ("open", "in_progress", "scheduled")
STATUS_WORDS = {
    "open": "open",
    "in_progress": "in progress",
    "scheduled": "scheduled",
    "resolved": "resolved",
    "cancelled": "cancelled",
}
SAFETY_KEYS = ("gas_smell", "carbon_monoxide_alarm", "water_near_outlets", "fire_or_smoke")
SAFETY_WORDS = {
    "gas_smell": "a gas smell",
    "carbon_monoxide_alarm": "a carbon monoxide alarm",
    "water_near_outlets": "water near outlets",
    "fire_or_smoke": "fire or smoke",
}
URGENCY_RANK = {"emergency": 0, "urgent": 1, "routine": 2}
UNIT_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 #\-]{0,29}$")
UNIT_PREFIXES = frozenset({"apt", "apartment", "unit", "suite", "ste", "no", "number"})
TICKET_TEXT = re.compile(r"^(?:WO[\s-]?)?(\d{4,9})$", re.IGNORECASE)
MIN_DESCRIPTION = 3
MAX_DESCRIPTION = 500
MAX_STORED_DESCRIPTION = 2000
REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
NAME_PUNCTUATION = frozenset(" '-.")
PUNCTUATION_RUN = re.compile(r"[ '\-.]{3,}")
CSV_COLUMNS = ("ticket", "created", "urgency", "status", "category", "unit", "tenant", "description", "text status")
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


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


@dataclass(frozen=True)
class SafetyAnswers:
    """The four questions that are asked first on every call. The tool refuses a report without all four."""

    gas_smell: bool
    carbon_monoxide_alarm: bool
    water_near_outlets: bool
    fire_or_smoke: bool

    @property
    def any_yes(self) -> bool:
        return any(self.as_dict().values())

    def as_dict(self) -> dict[str, bool]:
        return {key: getattr(self, key) for key in SAFETY_KEYS}

    def yes_words(self) -> str:
        return ", ".join(SAFETY_WORDS[key] for key, value in self.as_dict().items() if value)

    def as_json(self) -> str:
        return json.dumps(self.as_dict())

    def merged(self, stored: str) -> SafetyAnswers:
        """These answers together with the ones saved earlier on the same ticket. A yes is never taken back."""
        try:
            before = json.loads(stored)
        except ValueError:
            before = {}
        flags = {key: getattr(self, key) or before.get(key) is True for key in SAFETY_KEYS}
        return SafetyAnswers(**flags)


@dataclass(frozen=True)
class Triage:
    category: str
    urgency: str
    action: str
    by_safety: bool


def decide_triage(rule: TriageRule, safety: SafetyAnswers) -> Triage:
    """The urgency and action for a report. Any yes to a safety question makes it an emergency that transfers,
    whatever category and urgency the model chose."""
    if safety.any_yes:
        return Triage(rule.category, "emergency", "transfer", by_safety=True)
    return Triage(rule.category, rule.urgency, rule.action, by_safety=False)


def clean_unit(raw: str) -> str:
    unit = " ".join(raw.split())
    if not UNIT_TEXT.match(unit):
        raise RuleViolation(
            "invalid_unit",
            "That is not a unit number. Ask the caller for the apartment or unit, for example 4B, "
            "using letters and numbers only.",
        )
    return unit


def unit_key(unit: str) -> str:
    """The unit with its filler words, spaces and case removed, so `Apt 4B`, `#4b` and `4 B` are one unit."""
    tokens = re.findall(r"[a-z0-9]+", unit.lower())
    kept = [token for token in tokens if token not in UNIT_PREFIXES] or tokens
    return "".join(kept)


def clean_description(raw: str) -> str:
    words = (
        "".join(char for char in word if unicodedata.category(char) not in REFUSED_CATEGORIES) for word in raw.split()
    )
    text = " ".join(word for word in words if word)
    if len(text) < MIN_DESCRIPTION:
        raise RuleViolation("invalid_description", "Ask the caller to describe the problem in a few words.")
    if len(text) > MAX_DESCRIPTION:
        raise RuleViolation(
            "invalid_description", f"The description is longer than {MAX_DESCRIPTION} characters. Shorten it."
        )
    return text


def parse_ticket(text: str) -> int | None:
    """The row key behind a ticket number such as WO-1042, or None when the text is not a ticket number."""
    match = TICKET_TEXT.match(text.strip())
    if not match:
        return None
    key = int(match.group(1)) - TICKET_OFFSET
    return key if key >= 1 else None


def spoken_ticket(order: WorkOrder) -> str:
    return "W O " + " ".join(str(TICKET_OFFSET + order.id))


def csv_cell(value: str) -> str:
    """A spreadsheet runs a cell that starts with = + - or @ as a formula. A leading quote makes it plain text."""
    return f"'{value}" if value.startswith(FORMULA_STARTS) else value


def work_orders_csv(orders: list[WorkOrder]) -> str:
    """The work orders as CSV, one row per ticket. The phone number is left out on purpose."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for order in orders:
        row = (
            order.ticket,
            order.created_at.isoformat(),
            order.urgency,
            order.status,
            order.category,
            order.unit,
            order.tenant_name,
            order.description,
            order.sms_status,
        )
        writer.writerow([csv_cell(value) for value in row])
    return out.getvalue()


@dataclass(frozen=True)
class ReportResult:
    work_order: WorkOrder
    created: bool
    raised: bool = False
    limited: bool = False


def _lock_key(phone: str) -> int:
    """A signed 64 bit number for the advisory lock of one phone number."""
    return int.from_bytes(hashlib.sha256(f"work-order:{phone}".encode()).digest()[:8], "big", signed=True)


class WorkOrderService:
    def __init__(
        self,
        db: Database,
        schedule: Schedule,
        clock: Clock,
        duplicate_window: timedelta,
        max_tickets_per_hour: int = DEFAULT_MAX_TICKETS_PER_NUMBER_PER_HOUR,
    ) -> None:
        self.db = db
        self.schedule = schedule
        self.clock = clock
        self.duplicate_window = duplicate_window
        self.max_tickets_per_hour = max_tickets_per_hour

    def describe(self, order: WorkOrder) -> str:
        return f"{order.ticket} for unit {order.unit}, {order.category}"

    def _lock_number(self, session: Session, phone: str) -> None:
        """On Postgres, calls from one number take turns here until their transaction ends, so two reports of the
        same problem at once cannot both miss each other and make two tickets. SQLite writes one transaction at a
        time already."""
        if self.db.engine.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": _lock_key(phone)})

    def report(
        self,
        *,
        phone: str,
        callback_phone: str,
        tenant_name: str,
        unit: str,
        triage: Triage,
        description: str,
        safety: SafetyAnswers,
        call_id: str | None = None,
        text_phone: str = "",
    ) -> ReportResult:
        """Logs a work order, or adds the report to the open ticket of the same caller, unit and category that is
        still inside the duplicate window. `phone` is the number the call came from, and is empty when it is hidden.
        A hidden number never joins a ticket, because it says nothing about who is calling. Texts go to `phone`,
        unless `text_phone` is given. Only the operator's BROWSER_CALL_TEXT_NUMBER setting ever fills it, through the
        call manager, for a call from the admin page, and it needs a `phone`, because a hidden number gets no text.
        `callback_phone` is a note for the office. When it is given it has to be a complete number, and an empty one
        is allowed so that an emergency is never held up.

        A number that already made `max_tickets_per_hour` new tickets in the last hour gets a rule violation
        instead of another one. Calls with a hidden number share one count, so hiding the number is no way round it.
        An emergency is logged anyway, with `limited` set so that no text goes out for it."""
        if phone and not is_e164(phone):
            raise RuleViolation("invalid_number", "The number of the caller is not a complete phone number.")
        if callback_phone and not is_e164(callback_phone):
            raise RuleViolation(
                "invalid_number",
                "That is not a complete phone number. Ask the caller for the country code and every digit again.",
            )
        if text_phone and not (phone and is_e164(text_phone)):
            raise RuleViolation("invalid_number", "The number for the texts is not a complete phone number.")
        unit = clean_unit(unit)
        description = clean_description(description)
        now = self.clock.now()
        with self.db.session() as session:
            if phone:
                self._lock_number(session, phone)
            existing = self._duplicate(session, phone, unit, triage.category, now) if phone else None
            if existing is not None:
                raised = self._join(existing, triage, description, safety, now)
                session.commit()
                return ReportResult(existing, False, raised)
            limited = self._recent_tickets(session, phone, now) >= self.max_tickets_per_hour
            if limited and triage.urgency != "emergency":
                session.rollback()
                raise RuleViolation(
                    "too_many_requests",
                    "This number has already logged the most requests that one number may make in an hour, so no new "
                    "request was logged and no text was sent. Tell the caller that the office has the earlier "
                    "requests and will follow up. Do not try again. If the caller says yes to a safety question, "
                    "call report_issue again with that answer.",
                )
            order = WorkOrder(
                phone=phone,
                text_phone=text_phone,
                callback_phone=callback_phone,
                tenant_name=tenant_name,
                unit=unit,
                category=triage.category,
                urgency=triage.urgency,
                action=triage.action,
                description=description,
                safety_answers=safety.as_json(),
                call_id=call_id,
                created_at=now,
                updated_at=now,
            )
            session.add(order)
            session.commit()
            return ReportResult(order, True, limited=limited)

    def _recent_tickets(self, session: Session, phone: str, now: datetime) -> int:
        since = now - timedelta(hours=1)
        stmt = (
            select(func.count()).select_from(WorkOrder).where(WorkOrder.phone == phone, WorkOrder.created_at >= since)
        )
        return session.scalar(stmt) or 0

    def _duplicate(self, session: Session, phone: str, unit: str, category: str, now: datetime) -> WorkOrder | None:
        wanted = unit_key(unit)
        stmt = (
            select(WorkOrder)
            .where(
                WorkOrder.phone == phone,
                WorkOrder.category == category,
                WorkOrder.status.in_(OPEN_STATUSES),
                WorkOrder.created_at >= now - self.duplicate_window,
            )
            .order_by(WorkOrder.created_at.desc(), WorkOrder.id.desc())
            .with_for_update()
        )
        return next((order for order in session.scalars(stmt) if unit_key(order.unit) == wanted), None)

    def _join(self, order: WorkOrder, triage: Triage, description: str, safety: SafetyAnswers, now: datetime) -> bool:
        """Adds a new report to an open ticket. Returns True when the urgency of the ticket went up."""
        if description.lower() not in order.description.lower():
            local = self.schedule.local(now)
            note = f"\nUpdate {format_date_short(local.date())}, {format_time(local)}: {description}"
            if len(order.description) + len(note) <= MAX_STORED_DESCRIPTION:
                order.description += note
        raised = URGENCY_RANK[triage.urgency] < URGENCY_RANK.get(order.urgency, len(URGENCY_RANK))
        if raised:
            order.urgency = triage.urgency
            order.action = triage.action
        order.safety_answers = safety.merged(order.safety_answers).as_json()
        order.updated_at = now
        return raised

    def find_open(self, phone: str) -> list[WorkOrder]:
        """The open tickets of this number, newest first. An empty number matches nothing."""
        if not phone:
            return []
        with self.db.session() as session:
            stmt = (
                select(WorkOrder)
                .where(WorkOrder.phone == phone, WorkOrder.status.in_(OPEN_STATUSES))
                .order_by(WorkOrder.created_at.desc(), WorkOrder.id.desc())
            )
            return list(session.scalars(stmt))

    def find_recent(self, phone: str, limit: int = 3) -> list[WorkOrder]:
        """The latest tickets of this number in any status, newest first."""
        if not phone:
            return []
        with self.db.session() as session:
            stmt = (
                select(WorkOrder)
                .where(WorkOrder.phone == phone)
                .order_by(WorkOrder.created_at.desc(), WorkOrder.id.desc())
                .limit(limit)
            )
            return list(session.scalars(stmt))

    def get(self, ticket: str) -> WorkOrder | None:
        """Any ticket, for the admin page, which is behind the login."""
        key = parse_ticket(ticket)
        if key is None:
            return None
        with self.db.session() as session:
            return session.get(WorkOrder, key)

    def update_status(self, ticket: str, status: str) -> WorkOrder:
        """Moves a ticket to a new status and starts a new revision, which is what its next text is keyed on. Only
        the admin page calls it, behind the login."""
        if status not in STATUSES:
            raise RuleViolation("invalid_status", f"The status must be one of {', '.join(STATUSES)}.")
        key = parse_ticket(ticket)
        with self.db.session() as session:
            order = session.get(WorkOrder, key, with_for_update=True) if key is not None else None
            if order is None:
                session.rollback()
                raise RuleViolation("no_ticket", "There is no request with that ticket number.")
            if order.status == status:
                session.commit()
                raise RuleViolation("same_status", f"The request is already {STATUS_WORDS[status]}.")
            order.status = status
            order.revision += 1
            order.updated_at = self.clock.now()
            order.sms_status = "pending"
            order.sms_message_id = None
            order.sms_attempts = 0
            order.sms_status_at = None
            order.sms_channel = None
            order.sms_reason_code = None
            order.sms_reason = None
            session.commit()
            return order

    def mark_needs_office(self, ticket: str, reason: str) -> None:
        """Flags a ticket that a person at the office has to look at, for example when the on-call transfer failed."""
        key = parse_ticket(ticket)
        if key is None:
            return
        with self.db.session() as session:
            session.execute(
                update(WorkOrder)
                .where(WorkOrder.id == key)
                .values(needs_office=True, needs_office_reason=reason[:200], updated_at=self.clock.now())
            )
            session.commit()

    def list_for_admin(self, limit: int) -> list[WorkOrder]:
        """Emergencies first, then urgent, then routine, and the newest first inside each."""
        rank = case((WorkOrder.urgency == "emergency", 0), (WorkOrder.urgency == "urgent", 1), else_=2)
        with self.db.session() as session:
            stmt = select(WorkOrder).order_by(rank, WorkOrder.created_at.desc(), WorkOrder.id.desc()).limit(limit)
            return list(session.scalars(stmt))

    def counts(self) -> dict[str, int]:
        """The numbers on the summary cards."""
        with self.db.session() as session:

            def count(*conditions: ColumnElement[bool]) -> int:
                return session.scalar(select(func.count()).select_from(WorkOrder).where(*conditions)) or 0

            opened = WorkOrder.status.in_(OPEN_STATUSES)
            return {
                "open": count(opened),
                "emergencies": count(opened, WorkOrder.urgency == "emergency"),
                "needs_office": count(opened, WorkOrder.needs_office.is_(True)),
                "texts_failed": count(opened, WorkOrder.sms_status.in_(["failed", "blocked", "filtered"])),
            }
