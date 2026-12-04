from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from receptionist.llm import ToolCall
from receptionist.models import Appointment
from receptionist.schedule import Service
from receptionist.tools import CallContext, ToolInputError, ToolOutcome, parse_clock

from .conftest import CALLER, OTHER, World

NY = ZoneInfo("America/New_York")
CHECKUP = Service("Checkup and cleaning", 60)


def ctx(caller: str | None = CALLER) -> CallContext:
    return CallContext(call_id="call_test", caller=caller)


async def run(
    world: World, name: str, arguments: dict[str, Any] | None = None, context: CallContext | None = None
) -> ToolOutcome:
    return await world.state.toolbox.run(context or ctx(), ToolCall("t1", name, arguments or {}))


def appointments(world: World) -> list[Appointment]:
    with world.state.db.session() as session:
        return list(session.scalars(select(Appointment).order_by(Appointment.created_at)))


def start(hour: int, day: int = 3) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=NY).astimezone(UTC)


@pytest.mark.anyio
async def test_find_slots_lists_free_times_for_the_day(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Checkup and cleaning", "date": "2026-12-03"})
    assert not result.is_error
    assert "Thursday, December 3 (2026-12-03)" in result.text
    assert "09:00 (9:00 AM)" in result.text
    assert "Showing the first 8 of 15" in result.text
    assert "Offer at most three" in result.text


@pytest.mark.anyio
async def test_find_slots_never_lists_a_booked_time(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(9))
    result = await run(world, "find_slots", {"service": "Checkup", "date": "2026-12-03"})
    assert "09:00" not in result.text
    assert "09:30" not in result.text
    assert "10:00 (10:00 AM)" in result.text


@pytest.mark.anyio
async def test_find_slots_without_a_date_returns_the_next_day_with_free_times(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Checkup and cleaning"})
    assert "Wednesday, December 2 (2026-12-02)" in result.text
    assert "12:00 (12:00 PM)" in result.text
    assert "09:00" not in result.text


@pytest.mark.anyio
async def test_find_slots_filters_by_part_of_the_day(world: World) -> None:
    result = await run(
        world, "find_slots", {"service": "Emergency visit", "date": "2026-12-03", "after": "1 pm", "before": "15:00"}
    )
    assert "13:00" in result.text
    assert "14:30" in result.text
    assert "15:00" not in result.text
    assert "12:30" not in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["tomorrow", "12/03/2026", "2026-02-31", "2026-12-3", "", 20261203])
async def test_find_slots_refuses_dates_that_are_not_real_iso_dates(world: World, value: object) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": value})
    if value == "":
        assert not result.is_error
        return
    assert result.is_error
    assert "YYYY-MM-DD" in result.text or "must be text" in result.text


@pytest.mark.anyio
async def test_find_slots_tells_the_model_today_when_the_date_is_wrong(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": "soon"})
    assert "Today is 2026-12-02" in result.text


@pytest.mark.anyio
async def test_find_slots_refuses_a_past_date(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": "2026-12-01"})
    assert result.is_error
    assert "in the past" in result.text


@pytest.mark.anyio
async def test_find_slots_on_a_closed_day_names_the_reason_and_the_next_open_day(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": "2026-12-06"})
    assert "We are closed on Sundays." in result.text
    assert "The next day with free times for Filling (45 minutes) on Monday, December 7" in result.text


@pytest.mark.anyio
async def test_find_slots_on_a_closed_date_uses_the_closed_dates_setting(make_world: Callable[..., World]) -> None:
    world = make_world(closed_dates="2026-12-03")
    result = await run(world, "find_slots", {"service": "Filling", "date": "2026-12-03"})
    assert "We are closed on Thursday, December 3." in result.text
    assert "Friday, December 4" in result.text


@pytest.mark.anyio
async def test_find_slots_beyond_the_booking_window_is_refused(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": "2027-06-01"})
    assert result.is_error
    assert "60 days ahead" in result.text


@pytest.mark.anyio
async def test_find_slots_on_a_full_day_points_to_the_next_free_day(world: World) -> None:
    for index in range(8):
        world.state.appointments.book(
            phone=f"+14155559{index:03d}",
            sms_phone=OTHER,
            name="Liam Walker",
            service=Service("Day", 60),
            start=start(9 + index),
        )
    result = await run(world, "find_slots", {"service": "Checkup", "date": "2026-12-03"})
    assert "no free times for Checkup and cleaning on that day" in result.text
    assert "Friday, December 4" in result.text


@pytest.mark.anyio
async def test_find_slots_names_the_services_when_the_service_is_unknown(world: World) -> None:
    result = await run(world, "find_slots", {"service": "root canal", "date": "2026-12-03"})
    assert result.is_error
    assert "Filling (45 minutes)" in result.text


@pytest.mark.anyio
async def test_find_slots_requires_a_service(world: World) -> None:
    result = await run(world, "find_slots", {"date": "2026-12-03"})
    assert result.is_error
    assert "'service' is required" in result.text


@pytest.mark.anyio
async def test_book_creates_the_appointment_and_sends_the_text(world: World) -> None:
    context = ctx()
    result = await run(world, "book_appointment", world.booking(), context)
    assert not result.is_error
    assert result.outcome == "booked"
    assert "Thursday, December 3 at 10:00 AM for Emily Carter" in result.text
    assert "on its way to the number the caller is calling from" in result.text
    rows = appointments(world)
    assert len(rows) == 1
    assert rows[0].phone == CALLER
    assert rows[0].call_id == "call_test"
    assert world.sms.requests[0].to == CALLER
    assert context.booked == [rows[0].id]
    assert context.mutations == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("text", "minutes"),
    [("10:00", 600), ("9:30", 570), ("2:30 PM", 870), ("10 am", 600), ("12 pm", 720), ("12am", 0), ("14:05", 845)],
)
async def test_times_are_read_in_several_spellings(text: str, minutes: int) -> None:
    assert parse_clock(text, "time") == minutes


@pytest.mark.parametrize("text", ["25:00", "10:75", "banana", "13 pm", "0 am", ""])
def test_unreadable_times_are_refused(text: str) -> None:
    with pytest.raises(ToolInputError):
        parse_clock(text, "time")


@pytest.mark.anyio
async def test_book_accepts_a_twelve_hour_time(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(time="2:30 PM"))
    assert "2:30 PM" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["service", "date", "time", "customer_name"])
async def test_book_requires_every_field(world: World, missing: str) -> None:
    arguments = world.booking()
    del arguments[missing]
    result = await run(world, "book_appointment", arguments)
    assert result.is_error
    assert f"'{missing}' is required" in result.text
    assert appointments(world) == []


@pytest.mark.anyio
async def test_book_refuses_an_anonymous_caller(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(), ctx(None))
    assert result.is_error
    assert "number is hidden" in result.text
    assert appointments(world) == []


@pytest.mark.anyio
async def test_book_refuses_a_taken_slot(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(10))
    result = await run(world, "book_appointment", world.booking())
    assert result.is_error
    assert "just taken" in result.text
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_book_refuses_a_second_appointment_for_the_same_number(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "book_appointment", world.booking(time="14:00"))
    assert result.is_error
    assert "already has an appointment" in result.text
    assert len(appointments(world)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fields", "phrase"),
    [
        ({"date": "2026-12-06"}, "closed on Sundays"),
        ({"time": "07:00"}, "has to start and finish inside those hours"),
        ({"time": "16:30"}, "has to start and finish inside those hours"),
        ({"time": "10:15"}, "start every 30 minutes"),
        ({"date": "2026-12-02", "time": "11:00"}, "at least 2 hours notice"),
        ({"date": "2027-03-10"}, "60 days ahead"),
    ],
)
async def test_book_enforces_the_business_rules_in_code(world: World, fields: dict[str, str], phrase: str) -> None:
    result = await run(world, "book_appointment", world.booking(**fields))
    assert result.is_error
    assert phrase in result.text
    assert appointments(world) == []


@pytest.mark.anyio
async def test_book_refuses_a_time_that_does_not_exist_on_the_spring_forward_day(
    make_world: Callable[..., World],
) -> None:
    world = make_world(business_hours="sun 00:00-06:00")
    world.clock.set(datetime(2026, 3, 1, 15, 0, tzinfo=UTC))
    result = await run(world, "book_appointment", world.booking(date="2026-03-08", time="02:30"))
    assert result.is_error
    assert "does not exist" in result.text


@pytest.mark.anyio
async def test_book_accepts_a_slot_on_the_spring_forward_day_after_the_gap(make_world: Callable[..., World]) -> None:
    world = make_world(business_hours="sun 00:00-06:00")
    world.clock.set(datetime(2026, 3, 1, 15, 0, tzinfo=UTC))
    result = await run(world, "book_appointment", world.booking(date="2026-03-08", time="03:00"))
    assert not result.is_error


@pytest.mark.anyio
async def test_book_refuses_a_name_that_cannot_go_in_a_text(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(customer_name="Emily 42"))
    assert result.is_error
    assert "cannot go in a text message" in result.text


@pytest.mark.anyio
async def test_book_to_another_number_reads_the_digits_back_before_booking(world: World) -> None:
    context = ctx()
    first = await run(world, "book_appointment", world.booking(confirmation_number="415 555 0111"), context)
    assert not first.is_error
    assert first.text.startswith("Not booked yet.")
    assert "plus 1, 4 1 5, 5 5 5, 0 1 1 1" in first.text
    assert appointments(world) == []
    assert context.pending_number == OTHER
    second = await run(world, "book_appointment", world.booking(confirmation_number="+14155550111"), context)
    assert not second.is_error
    assert "number ending in 0111" in second.text
    assert world.sms.requests[0].to == OTHER
    row = appointments(world)[0]
    assert (row.phone, row.sms_phone) == (CALLER, OTHER)
    assert context.pending_number is None


@pytest.mark.anyio
async def test_a_different_number_on_the_second_call_asks_for_a_new_read_back(world: World) -> None:
    context = ctx()
    await run(world, "book_appointment", world.booking(confirmation_number=OTHER), context)
    again = await run(world, "book_appointment", world.booking(confirmation_number="+14155550122"), context)
    assert again.text.startswith("Not booked yet.")
    assert context.pending_number == "+14155550122"
    assert appointments(world) == []


@pytest.mark.anyio
async def test_an_invalid_confirmation_number_is_refused_and_clears_the_pending_number(world: World) -> None:
    context = ctx()
    await run(world, "book_appointment", world.booking(confirmation_number=OTHER), context)
    result = await run(world, "book_appointment", world.booking(confirmation_number="555 0100"), context)
    assert result.is_error
    assert "country code and every digit" in result.text
    assert context.pending_number is None


@pytest.mark.anyio
async def test_a_confirmation_number_equal_to_the_caller_books_straight_away(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(confirmation_number="(415) 555-0100"))
    assert not result.is_error
    assert "calling from" in result.text


@pytest.mark.anyio
async def test_book_reports_a_failed_text_without_undoing_the_booking(world: World) -> None:
    world.sms.errors.append(RuntimeError("sender down"))
    result = await run(world, "book_appointment", world.booking())
    assert not result.is_error
    assert result.outcome == "booked"
    assert "Booked:" in result.text
    assert "the text did not go through" in result.text
    assert "Do not offer to cancel" in result.text
    rows = appointments(world)
    assert len(rows) == 1
    assert rows[0].status == "booked"
    assert rows[0].sms_status == "failed"


@pytest.mark.anyio
async def test_a_repeated_identical_booking_makes_no_second_text(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    again = await run(world, "book_appointment", world.booking())
    assert "already booked" in again.text
    assert len(world.sms.requests) == 1
    assert len(appointments(world)) == 1


@pytest.mark.anyio
async def test_a_call_may_send_at_most_three_texts(world: World) -> None:
    context = ctx()
    await run(world, "book_appointment", world.booking(), context)
    for hour in (11, 12):
        await run(world, "reschedule_appointment", {"date": "2026-12-03", "time": f"{hour}:00"}, context)
    assert len(world.sms.requests) == 3
    fourth = await run(world, "reschedule_appointment", {"date": "2026-12-03", "time": "13:00"}, context)
    assert "text could not be sent" in fourth.text
    assert len(world.sms.requests) == 3
    assert appointments(world)[0].starts_at == start(13)


@pytest.mark.anyio
async def test_find_my_appointment_reports_the_callers_own_booking(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "find_my_appointment")
    assert "Checkup and cleaning on Thursday, December 3 at 10:00 AM under the name Emily Carter" in result.text


@pytest.mark.anyio
async def test_find_my_appointment_without_a_booking_says_so(world: World) -> None:
    result = await run(world, "find_my_appointment")
    assert not result.is_error
    assert "no upcoming appointment" in result.text


@pytest.mark.anyio
async def test_find_my_appointment_never_shows_another_numbers_booking(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(10))
    result = await run(world, "find_my_appointment")
    assert "Liam" not in result.text
    assert "no upcoming appointment" in result.text


@pytest.mark.anyio
async def test_find_my_appointment_refuses_an_anonymous_caller(world: World) -> None:
    assert (await run(world, "find_my_appointment", None, ctx(None))).is_error


@pytest.mark.anyio
async def test_reschedule_moves_the_booking_and_sends_a_new_text(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "reschedule_appointment", {"date": "2026-12-04", "time": "15:00"})
    assert not result.is_error
    assert result.outcome == "rescheduled"
    assert "Friday, December 4 at 3:00 PM" in result.text
    rows = appointments(world)
    assert len(rows) == 1
    assert rows[0].revision == 2
    assert [r.template for r in world.sms.requests] == [
        "sent_Appointment_Confirmation_1",
        "sent_Appointment_Reschedule_1",
    ]


@pytest.mark.anyio
async def test_reschedule_without_an_appointment_is_refused(world: World) -> None:
    result = await run(world, "reschedule_appointment", {"date": "2026-12-04", "time": "15:00"})
    assert result.is_error
    assert "no upcoming appointment" in result.text


@pytest.mark.anyio
async def test_reschedule_only_touches_the_callers_own_booking(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(10))
    result = await run(world, "reschedule_appointment", {"date": "2026-12-04", "time": "15:00"})
    assert result.is_error
    assert appointments(world)[0].starts_at == start(10)


@pytest.mark.anyio
async def test_reschedule_into_a_taken_slot_keeps_the_old_booking(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(14))
    await run(world, "book_appointment", world.booking())
    result = await run(world, "reschedule_appointment", {"date": "2026-12-03", "time": "14:00"})
    assert result.is_error
    mine = next(row for row in appointments(world) if row.phone == CALLER)
    assert mine.starts_at == start(10)


@pytest.mark.anyio
async def test_cancel_removes_the_callers_booking(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "cancel_appointment")
    assert result.outcome == "cancelled"
    assert "Cancelled: Checkup and cleaning on Thursday, December 3 at 10:00 AM" in result.text
    assert appointments(world)[0].status == "cancelled"


@pytest.mark.anyio
async def test_cancel_without_a_booking_is_refused(world: World) -> None:
    assert (await run(world, "cancel_appointment")).is_error


@pytest.mark.anyio
async def test_cancel_refuses_an_anonymous_caller(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(10))
    assert (await run(world, "cancel_appointment", None, ctx(None))).is_error
    assert appointments(world)[0].status == "booked"


@pytest.mark.anyio
async def test_a_phone_argument_cannot_point_a_tool_at_another_persons_booking(world: World) -> None:
    world.state.appointments.book(phone=OTHER, sms_phone=OTHER, name="Liam Walker", service=CHECKUP, start=start(10))
    for name in ("cancel_appointment", "find_my_appointment", "reschedule_appointment"):
        arguments = {
            "phone": OTHER,
            "number": OTHER,
            "caller": OTHER,
            "appointment_id": "any",
            "date": "2026-12-04",
            "time": "15:00",
        }
        result = await run(world, name, arguments)
        assert "Liam" not in result.text
    assert appointments(world)[0].status == "booked"
    assert appointments(world)[0].starts_at == start(10)


@pytest.mark.anyio
async def test_transfer_returns_the_transfer_action(world: World) -> None:
    result = await run(world, "transfer_to_front_desk")
    assert result.action == "transfer"


@pytest.mark.anyio
async def test_end_call_returns_the_end_action(world: World) -> None:
    assert (await run(world, "end_call")).action == "end"


@pytest.mark.anyio
async def test_without_a_front_desk_the_transfer_tool_does_not_exist(make_world: Callable[..., World]) -> None:
    world = make_world(front_desk_number="")
    assert "transfer_to_front_desk" not in [spec.name for spec in world.state.toolbox.specs]
    result = await run(world, "transfer_to_front_desk")
    assert result.is_error
    assert "There is no tool called 'transfer_to_front_desk'" in result.text


@pytest.mark.anyio
async def test_an_unknown_tool_is_answered_with_the_list_of_real_tools(world: World) -> None:
    result = await run(world, "refund_everyone")
    assert result.is_error
    assert "find_slots" in result.text
    assert "end_call" in result.text


@pytest.mark.anyio
async def test_malformed_arguments_are_returned_as_text(world: World) -> None:
    result = await world.state.toolbox.run(
        ctx(), ToolCall("t1", "find_slots", {}, error="The tool arguments were not valid JSON.")
    )
    assert result.is_error
    assert "not valid JSON" in result.text
    assert "Call it again" in result.text


@pytest.mark.anyio
async def test_a_failing_tool_answers_with_a_safe_message(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(world.state.appointments, "find_active", broken)
    result = await run(world, "find_my_appointment")
    assert result.is_error
    assert "secret" not in result.text
    assert "offer the front desk" in result.text


@pytest.mark.anyio
async def test_long_arguments_are_refused(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(customer_name="a" * 100))
    assert result.is_error


def test_the_tool_specs_are_valid_json_schema_objects(world: World) -> None:
    names = [spec.name for spec in world.state.toolbox.specs]
    assert names == [
        "find_slots",
        "book_appointment",
        "find_my_appointment",
        "reschedule_appointment",
        "cancel_appointment",
        "transfer_to_front_desk",
        "end_call",
    ]
    for spec in world.state.toolbox.specs:
        assert spec.parameters["type"] == "object"
        assert set(spec.parameters["required"]) <= set(spec.parameters["properties"])


def test_booking_does_not_expose_a_phone_parameter_to_the_model(world: World) -> None:
    for spec in world.state.toolbox.specs:
        assert "phone" not in spec.parameters["properties"]
        assert "appointment_id" not in spec.parameters["properties"]


def count(world: World) -> int:
    with world.state.db.session() as session:
        return session.scalar(select(func.count()).select_from(Appointment)) or 0


# The weekday argument: the model names a weekday and a date, and the tools refuse the pair when they disagree.


@pytest.mark.anyio
@pytest.mark.parametrize("spelling", ["Thursday", "thursday", "THURSDAY", " Thu ", "thurs", "Thur"])
async def test_book_with_a_matching_weekday_books_and_names_the_weekday(world: World, spelling: str) -> None:
    result = await run(world, "book_appointment", world.booking(weekday=spelling))
    assert not result.is_error
    assert result.outcome == "booked"
    assert "Thursday, December 3 at 10:00 AM" in result.text
    assert len(appointments(world)) == 1


@pytest.mark.anyio
async def test_book_without_a_weekday_still_books_and_names_the_weekday(world: World) -> None:
    arguments = world.booking(date="2026-12-08")
    assert "weekday" not in arguments
    result = await run(world, "book_appointment", arguments)
    assert not result.is_error
    assert "Tuesday, December 8 at 10:00 AM" in result.text
    assert len(appointments(world)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("blank", [None, "", "  "])
async def test_book_treats_a_blank_weekday_as_missing(world: World, blank: str | None) -> None:
    result = await run(world, "book_appointment", world.booking(weekday=blank))
    assert not result.is_error
    assert len(appointments(world)) == 1


@pytest.mark.anyio
async def test_book_refuses_a_weekday_that_does_not_match_the_date_and_writes_nothing(world: World) -> None:
    context = ctx()
    result = await run(world, "book_appointment", world.booking(date="2026-12-08", weekday="Thursday"), context)
    assert result.is_error
    assert result.outcome is None
    assert "Tuesday, December 8 (2026-12-08) is a Tuesday, not a Thursday" in result.text
    assert "Thursday, December 10 (2026-12-10)" in result.text
    assert "confirm" in result.text
    assert "Nothing was changed" in result.text
    assert appointments(world) == []
    assert world.sms.requests == []
    assert context.mutations == 0
    assert context.booked == []


@pytest.mark.anyio
async def test_a_confirmed_weekday_and_date_pair_books_after_a_refusal(world: World) -> None:
    refused = await run(world, "book_appointment", world.booking(date="2026-12-08", weekday="Thursday"))
    assert refused.is_error
    booked = await run(world, "book_appointment", world.booking(date="2026-12-10", weekday="Thursday"))
    assert not booked.is_error
    assert "Thursday, December 10 at 10:00 AM" in booked.text
    assert [row.starts_at.date().isoformat() for row in appointments(world)] == ["2026-12-10"]


@pytest.mark.anyio
async def test_a_weekday_mismatch_does_not_start_the_other_number_confirmation(world: World) -> None:
    context = ctx()
    arguments = world.booking(date="2026-12-08", weekday="Thursday", confirmation_number=OTHER)
    result = await run(world, "book_appointment", arguments, context)
    assert result.is_error
    assert context.pending_number is None
    assert appointments(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["Thursday!", "Th", "12", "Funday", "Thursday 3", "Thürsday"])
async def test_book_refuses_a_weekday_that_is_not_a_weekday_name(world: World, value: str) -> None:
    result = await run(world, "book_appointment", world.booking(weekday=value))
    assert result.is_error
    assert "'weekday' must be a weekday name" in result.text
    assert appointments(world) == []


@pytest.mark.anyio
async def test_book_refuses_a_weekday_that_is_not_text(world: World) -> None:
    result = await run(world, "book_appointment", world.booking(weekday=4))
    assert result.is_error
    assert "'weekday' must be text" in result.text
    assert appointments(world) == []


@pytest.mark.anyio
async def test_find_slots_with_a_matching_weekday_lists_times_and_names_the_day(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Checkup", "date": "2026-12-08", "weekday": "tuesday"})
    assert not result.is_error
    assert "Tuesday, December 8 (2026-12-08)" in result.text


@pytest.mark.anyio
async def test_find_slots_refuses_a_weekday_that_does_not_match_the_date(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Checkup", "date": "2026-12-08", "weekday": "Thursday"})
    assert result.is_error
    assert "Tuesday, December 8 (2026-12-08) is a Tuesday, not a Thursday" in result.text
    assert "Free times" not in result.text


@pytest.mark.anyio
async def test_find_slots_checks_the_weekday_before_the_closed_day_rule(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Filling", "date": "2026-12-06", "weekday": "Monday"})
    assert result.is_error
    assert "Sunday, December 6 (2026-12-06) is a Sunday, not a Monday" in result.text
    assert "closed" not in result.text


@pytest.mark.anyio
async def test_a_weekday_without_a_date_is_refused(world: World) -> None:
    result = await run(world, "find_slots", {"service": "Checkup", "weekday": "Thursday"})
    assert result.is_error
    assert "'weekday' needs a date" in result.text


@pytest.mark.anyio
async def test_reschedule_refuses_a_weekday_that_does_not_match_and_keeps_the_booking(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "reschedule_appointment", {"date": "2026-12-08", "weekday": "Friday", "time": "15:00"})
    assert result.is_error
    assert "Tuesday, December 8 (2026-12-08) is a Tuesday, not a Friday" in result.text
    assert "Friday, December 11 (2026-12-11)" in result.text
    rows = appointments(world)
    assert len(rows) == 1
    assert rows[0].revision == 1
    assert rows[0].starts_at == start(10)
    assert len(world.sms.requests) == 1


@pytest.mark.anyio
async def test_reschedule_with_a_matching_weekday_moves_the_booking(world: World) -> None:
    await run(world, "book_appointment", world.booking())
    result = await run(world, "reschedule_appointment", {"date": "2026-12-04", "weekday": "Friday", "time": "15:00"})
    assert not result.is_error
    assert "Friday, December 4 at 3:00 PM" in result.text
    assert appointments(world)[0].revision == 2


def test_the_date_tools_offer_an_optional_weekday_argument(world: World) -> None:
    specs = {spec.name: spec for spec in world.state.toolbox.specs}
    for name in ("find_slots", "book_appointment", "reschedule_appointment"):
        schema = specs[name].parameters
        assert schema["properties"]["weekday"]["type"] == "string"
        assert "weekday" not in schema["required"]
        assert "weekday" in specs[name].description
    for name in ("find_my_appointment", "cancel_appointment"):
        assert "weekday" not in specs[name].parameters["properties"]
