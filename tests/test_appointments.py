from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from receptionist.appointments import BookingResult, clean_name, unit_of
from receptionist.models import Appointment, AppointmentUnit
from receptionist.schedule import RuleViolation, Service

from .conftest import CALLER, OTHER, World

NY = ZoneInfo("America/New_York")
CHECKUP = Service("Checkup and cleaning", 60)
QUICK = Service("Emergency visit", 30)
WORKERS = 8


def at(day: str, hour: int, minute: int = 0) -> datetime:
    year, month, day_of_month = (int(part) for part in day.split("-"))
    return datetime(year, month, day_of_month, hour, minute, tzinfo=NY).astimezone(UTC)


def book(
    world: World,
    phone: str = CALLER,
    *,
    hour: int = 10,
    minute: int = 0,
    service: Service = CHECKUP,
    day: str = "2026-12-03",
    name: str = "Emily Carter",
    sms: str | None = None,
) -> BookingResult:
    return world.state.appointments.book(
        phone=phone, sms_phone=sms or phone, name=name, service=service, start=at(day, hour, minute), call_id="call_1"
    )


def count(world: World, model: type) -> int:
    with world.state.db.session() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def violation(code: str) -> pytest.RaisesExc[RuleViolation]:
    return pytest.raises(RuleViolation, check=lambda error: error.code == code)


def test_a_booking_stores_the_appointment_and_one_unit_per_five_minutes(world: World) -> None:
    result = book(world)
    assert result.created
    assert result.appointment.status == "booked"
    assert result.appointment.ends_at - result.appointment.starts_at == timedelta(hours=1)
    assert count(world, AppointmentUnit) == 12


def test_the_same_request_twice_returns_the_first_booking(world: World) -> None:
    first = book(world)
    second = book(world)
    assert not second.created
    assert second.appointment.id == first.appointment.id
    assert count(world, Appointment) == 1


def test_a_second_appointment_for_one_number_is_refused(world: World) -> None:
    book(world)
    with violation("has_appointment"):
        book(world, hour=14)
    assert count(world, Appointment) == 1


def test_the_message_for_a_second_appointment_names_the_first(world: World) -> None:
    book(world)
    with pytest.raises(RuleViolation) as error:
        book(world, hour=14)
    assert "Thursday, December 3 at 10:00 AM" in error.value.message


def test_a_taken_slot_is_refused_for_another_number(world: World) -> None:
    book(world)
    with violation("slot_taken"):
        book(world, OTHER)


def test_a_slot_that_overlaps_a_longer_booking_is_refused(world: World) -> None:
    book(world)
    with violation("slot_taken"):
        book(world, OTHER, hour=10, minute=30, service=QUICK)


def test_a_booking_that_starts_where_another_ends_is_allowed(world: World) -> None:
    book(world)
    assert book(world, OTHER, hour=11).created


def test_a_booking_that_ends_where_another_starts_is_allowed(world: World) -> None:
    book(world, hour=10)
    assert book(world, OTHER, hour=9, minute=30, service=QUICK).created


def test_cancelling_frees_the_slot_for_someone_else(world: World) -> None:
    book(world)
    world.state.appointments.cancel(CALLER)
    assert count(world, AppointmentUnit) == 0
    assert book(world, OTHER).created


def test_a_caller_can_book_again_after_cancelling(world: World) -> None:
    book(world)
    world.state.appointments.cancel(CALLER)
    assert book(world, hour=14).created
    with world.state.db.session() as session:
        statuses = sorted(session.scalars(select(Appointment.status)))
    assert statuses == ["booked", "cancelled"]


def test_cancelling_without_an_appointment_is_refused(world: World) -> None:
    with violation("no_appointment"):
        world.state.appointments.cancel(CALLER)


def test_a_number_cannot_cancel_another_numbers_appointment(world: World) -> None:
    book(world)
    with violation("no_appointment"):
        world.state.appointments.cancel(OTHER)
    assert world.state.appointments.find_active(CALLER) is not None


def test_rescheduling_moves_the_units_and_raises_the_revision(world: World) -> None:
    created = book(world).appointment
    moved = world.state.appointments.reschedule(CALLER, at("2026-12-03", 14))
    assert moved.id == created.id
    assert moved.revision == 2
    assert moved.starts_at == at("2026-12-03", 14)
    assert count(world, AppointmentUnit) == 12
    assert book(world, OTHER).created


def test_rescheduling_resets_the_text_state(world: World) -> None:
    created = book(world).appointment
    world.state.sms.send(created.id)
    moved = world.state.appointments.reschedule(CALLER, at("2026-12-03", 14))
    assert moved.sms_status == "pending"
    assert moved.sms_message_id is None
    assert moved.sms_attempts == 0


def test_a_booking_can_move_by_less_than_its_own_length(world: World) -> None:
    book(world)
    moved = world.state.appointments.reschedule(CALLER, at("2026-12-03", 10, 30))
    assert moved.starts_at == at("2026-12-03", 10, 30)
    assert count(world, AppointmentUnit) == 12


def test_rescheduling_into_a_taken_slot_keeps_the_original(world: World) -> None:
    book(world)
    book(world, OTHER, hour=14)
    with violation("slot_taken"):
        world.state.appointments.reschedule(CALLER, at("2026-12-03", 14))
    kept = world.state.appointments.find_active(CALLER)
    assert kept is not None
    assert kept.starts_at == at("2026-12-03", 10)
    assert kept.revision == 1
    assert count(world, AppointmentUnit) == 24


def test_rescheduling_to_the_same_time_is_refused(world: World) -> None:
    book(world)
    with violation("same_time"):
        world.state.appointments.reschedule(CALLER, at("2026-12-03", 10))


def test_rescheduling_follows_the_same_rules_as_booking(world: World) -> None:
    book(world)
    with violation("closed"):
        world.state.appointments.reschedule(CALLER, at("2026-12-06", 10))
    with violation("too_soon"):
        world.state.appointments.reschedule(CALLER, at("2026-12-02", 11))
    with violation("outside_hours"):
        world.state.appointments.reschedule(CALLER, at("2026-12-03", 20))


def test_a_number_cannot_reschedule_another_numbers_appointment(world: World) -> None:
    book(world)
    with violation("no_appointment"):
        world.state.appointments.reschedule(OTHER, at("2026-12-03", 14))
    assert world.state.appointments.find_active(CALLER) is not None


def test_booking_follows_every_schedule_rule(world: World) -> None:
    with violation("closed"):
        book(world, day="2026-12-06")
    with violation("outside_hours"):
        book(world, hour=18)
    with violation("off_grid"):
        book(world, minute=15)
    with violation("too_soon"):
        book(world, day="2026-12-02", hour=11)
    with violation("too_far"):
        book(world, day="2027-03-03")
    assert count(world, Appointment) == 0


def test_a_past_appointment_stops_blocking_the_number(world: World) -> None:
    book(world)
    world.clock.set(at("2026-12-03", 12))
    assert world.state.appointments.find_active(CALLER) is None
    assert book(world, day="2026-12-07").created
    with world.state.db.session() as session:
        statuses = sorted(session.scalars(select(Appointment.status)))
    assert statuses == ["booked", "completed"]


def test_a_cancel_after_the_visit_finds_nothing(world: World) -> None:
    book(world)
    world.clock.set(at("2026-12-03", 12))
    with violation("no_appointment"):
        world.state.appointments.cancel(CALLER)


def test_sweep_completes_appointments_that_ended(world: World) -> None:
    book(world)
    book(world, OTHER, hour=15)
    world.clock.set(at("2026-12-03", 11, 30))
    assert world.state.appointments.sweep() == 1


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("Emily Carter", "Emily Carter"),
        ("  emily   carter ", "emily carter"),
        ("Jos\u00e9 Garc\u00eda", "Jos\u00e9 Garc\u00eda"),
        ("Jose\u0301", "Jos\u00e9"),
        ("O\u2019Brien", "O'Brien"),
        ("Anne-Marie", "Anne-Marie"),
        ("Dr. Moore", "Dr. Moore"),
    ],
)
def test_clean_name_accepts_ordinary_names(raw: str, clean: str) -> None:
    assert clean_name(raw) == clean


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "E",
        "Emily 42",
        "Emily <b>",
        "x" * 31,
        "123",
        "Emily\nCarter; DROP",
        "\U0001f600 Emily",
        "--",
        "Emily ... ... Carter",
    ],
)
def test_clean_name_refuses_text_that_does_not_belong_in_a_text_message(raw: str) -> None:
    with violation("invalid_name"):
        clean_name(raw)


def test_a_booking_refuses_a_bad_name_before_touching_the_database(world: World) -> None:
    with violation("invalid_name"):
        book(world, name="Emily 42")
    assert count(world, Appointment) == 0


def test_free_slots_exclude_booked_times_and_overlaps(world: World) -> None:
    book(world)
    slots = world.state.appointments.slots(at("2026-12-03", 0).astimezone(NY).date(), CHECKUP, limit=99)
    times = [f"{s.start.astimezone(NY):%H:%M}" for s in slots]
    assert "10:00" not in times
    assert "09:30" not in times
    assert "10:30" not in times
    assert "09:00" in times
    assert "11:00" in times


def test_free_slots_skip_times_inside_the_notice_window(world: World) -> None:
    slots = world.state.appointments.slots(date(2026, 12, 2), CHECKUP, limit=99)
    assert f"{slots[0].start.astimezone(NY):%H:%M}" == "12:00"


def test_free_slots_honour_after_and_before(world: World) -> None:
    day = at("2026-12-03", 0).astimezone(NY).date()
    slots = world.state.appointments.slots(day, QUICK, after=13 * 60, before=14 * 60 + 1, limit=99)
    assert [f"{s.start.astimezone(NY):%H:%M}" for s in slots] == ["13:00", "13:30", "14:00"]


def test_free_slots_respect_the_limit(world: World) -> None:
    day = at("2026-12-03", 0).astimezone(NY).date()
    assert len(world.state.appointments.slots(day, QUICK, limit=3)) == 3


def test_free_slots_beyond_the_horizon_are_empty(world: World) -> None:
    day = at("2027-06-01", 0).astimezone(NY).date()
    assert world.state.appointments.slots(day, QUICK) == []


def test_next_open_day_skips_closed_and_full_days(world: World) -> None:
    for hour in range(9, 17):
        book(world, f"+1415555{2000 + hour}", hour=hour, service=Service("Hour", 30), day="2026-12-04")
        book(world, f"+1415555{3000 + hour}", hour=hour, minute=30, service=Service("Hour", 30), day="2026-12-04")
    friday = at("2026-12-04", 0).astimezone(NY).date()
    found = world.state.appointments.next_open_day(QUICK, from_day=friday)
    assert found is not None
    assert found[0].isoformat() == "2026-12-05"


def test_next_open_day_skips_sunday(world: World) -> None:
    saturday = at("2026-12-05", 0).astimezone(NY).date()
    for hour in range(9, 13):
        for minute in (0, 30):
            book(
                world,
                f"+1415555{4000 + hour * 2 + minute // 30}",
                hour=hour,
                minute=minute,
                service=QUICK,
                day="2026-12-05",
            )
    found = world.state.appointments.next_open_day(QUICK, from_day=saturday)
    assert found is not None
    assert found[0].isoformat() == "2026-12-07"


def test_the_database_itself_refuses_a_second_active_appointment_for_a_number(world: World) -> None:
    book(world)
    with world.state.db.session() as session:
        session.add(
            Appointment(
                id="manual",
                phone=CALLER,
                sms_phone=CALLER,
                customer_name="Emily Carter",
                service="Filling",
                starts_at=at("2026-12-04", 9),
                ends_at=at("2026-12-04", 10),
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_the_database_itself_refuses_two_appointments_on_one_unit(world: World) -> None:
    book(world)
    with world.state.db.session() as session:
        first = session.scalar(select(Appointment))
        assert first is not None
        session.add(
            Appointment(
                id="manual",
                phone=OTHER,
                sms_phone=OTHER,
                customer_name="Liam Walker",
                service="Filling",
                starts_at=at("2026-12-03", 10),
                ends_at=at("2026-12-03", 11),
            )
        )
        session.add(AppointmentUnit(unit=unit_of(at("2026-12-03", 10)), appointment_id="manual"))
        with pytest.raises(IntegrityError):
            session.commit()


def race(work: list[Callable[[], object]]) -> list[object]:
    barrier = threading.Barrier(len(work))

    def run(job: Callable[[], object]) -> object:
        barrier.wait()
        try:
            return job()
        except RuleViolation as error:
            return error

    with ThreadPoolExecutor(len(work)) as pool:
        return list(pool.map(run, work))


def test_eight_callers_racing_for_one_slot_produce_one_booking(world: World) -> None:
    jobs = [lambda n=n: book(world, f"+14155551{n:03d}") for n in range(WORKERS)]
    results = race(jobs)  # type: ignore[arg-type]
    wins = [r for r in results if not isinstance(r, RuleViolation)]
    losses = [r for r in results if isinstance(r, RuleViolation)]
    assert len(wins) == 1
    assert [r.code for r in losses] == ["slot_taken"] * (WORKERS - 1)
    assert count(world, Appointment) == 1
    assert count(world, AppointmentUnit) == 12


def test_eight_overlapping_slots_produce_one_booking(world: World) -> None:
    jobs = [
        lambda n=n: book(world, f"+14155552{n:03d}", hour=10, minute=n * 5 % 30, service=QUICK) for n in range(WORKERS)
    ]
    results = race(jobs)  # type: ignore[arg-type]
    wins = [r for r in results if not isinstance(r, RuleViolation)]
    assert 1 <= len(wins) <= 2
    with world.state.db.session() as session:
        units = list(session.scalars(select(AppointmentUnit.unit)))
    assert len(units) == len(set(units)) == len(wins) * 6


def test_eight_requests_from_one_number_produce_one_appointment(world: World) -> None:
    jobs = [lambda n=n: book(world, hour=9 + n) for n in range(WORKERS)]
    results = race(jobs)  # type: ignore[arg-type]
    wins = [r for r in results if not isinstance(r, RuleViolation)]
    assert len(wins) == 1
    assert {r.code for r in results if isinstance(r, RuleViolation)} == {"has_appointment"}
    assert count(world, Appointment) == 1
    assert count(world, AppointmentUnit) == 12


def test_eight_identical_requests_from_one_number_create_one_booking(world: World) -> None:
    results = race([lambda: book(world) for _ in range(WORKERS)])
    assert all(not isinstance(r, RuleViolation) for r in results)
    assert sum(1 for r in results if isinstance(r, BookingResult) and r.created) == 1
    assert count(world, Appointment) == 1


def test_eight_callers_in_eight_different_slots_all_succeed(world: World) -> None:
    jobs = [lambda n=n: book(world, f"+14155553{n:03d}", hour=9 + n) for n in range(WORKERS)]
    results = race(jobs)  # type: ignore[arg-type]
    assert all(not isinstance(r, RuleViolation) for r in results)
    assert count(world, Appointment) == WORKERS
    assert count(world, AppointmentUnit) == WORKERS * 12


def test_two_reschedules_at_once_leave_one_consistent_appointment(world: World) -> None:
    book(world)
    jobs = [
        lambda n=n: world.state.appointments.reschedule(CALLER, at("2026-12-03", 12 + n % 4)) for n in range(WORKERS)
    ]
    race(jobs)  # type: ignore[arg-type]
    appointment = world.state.appointments.find_active(CALLER)
    assert appointment is not None
    assert count(world, Appointment) == 1
    with world.state.db.session() as session:
        units = sorted(session.scalars(select(AppointmentUnit.unit)))
    first = unit_of(appointment.starts_at)
    assert units == list(range(first, first + 12))


def test_a_cancel_racing_a_reschedule_leaves_matching_units(world: World) -> None:
    book(world)
    race(
        [
            lambda: world.state.appointments.cancel(CALLER),
            lambda: world.state.appointments.reschedule(CALLER, at("2026-12-03", 14)),
        ]
    )
    with world.state.db.session() as session:
        appointment = session.scalar(select(Appointment))
    units = count(world, AppointmentUnit)
    assert appointment is not None
    assert units == (12 if appointment.status == "booked" else 0)
