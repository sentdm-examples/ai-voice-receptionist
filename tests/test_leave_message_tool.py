"""The leave_message tool: its arguments, its refusals, the caller ID that always comes from the session, and the
guarantee that it never sends a text."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from receptionist.llm import ToolCall
from receptionist.models import OfficeMessage, WorkOrder
from receptionist.tools import CallContext, ToolOutcome

from .conftest import CALLER, FRONT_DESK, ON_CALL, OTHER, World

AFTER_HOURS = datetime(2026, 12, 2, 23, 0, tzinfo=UTC)
SUNDAY = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)


def ctx(caller: str | None = CALLER, call_id: str = "call_test") -> CallContext:
    return CallContext(call_id=call_id, caller=caller)


def note(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "name": "Maria Lopez",
        "topic": "rent",
        "message": "I have a question about my rent for December.",
    }
    arguments.update(overrides)
    return arguments


async def leave(
    world: World, arguments: dict[str, Any] | None = None, context: CallContext | None = None, **overrides: Any
) -> ToolOutcome:
    given = note(**overrides) if arguments is None else arguments
    return await world.state.toolbox.run(context or ctx(), ToolCall("t1", "leave_message", given))


def messages(world: World) -> list[OfficeMessage]:
    with world.state.db.session() as session:
        return list(session.scalars(select(OfficeMessage).order_by(OfficeMessage.id)))


def spec_of(world: World, name: str = "leave_message") -> Any:
    return next(spec for spec in world.state.toolbox.specs if spec.name == name)


def test_the_tool_asks_for_a_name_a_topic_and_a_message(world: World) -> None:
    schema = spec_of(world).parameters
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["name", "topic", "message"]
    assert set(schema["properties"]) == {"name", "topic", "message", "callback_phone"}


def test_the_topic_argument_is_the_list_of_topics(world: World) -> None:
    assert spec_of(world).parameters["properties"]["topic"]["enum"] == ["leasing", "rent", "complaint", "other"]


def test_the_callback_number_is_the_only_phone_argument_and_it_is_optional(world: World) -> None:
    schema = spec_of(world).parameters
    assert "callback_phone" not in schema["required"]
    for key in ("phone", "caller", "caller_id", "from", "number", "to", "recipient", "sms_phone"):
        assert key not in schema["properties"]


def test_the_description_says_the_caller_id_comes_from_the_call_and_no_text_is_sent(world: World) -> None:
    text = spec_of(world).description
    assert "number the caller is calling from" in text
    assert "never sends a text" in text
    assert "next business day" in text
    assert "leasing, rent or a" in text
    assert "complaint" in text


def test_the_callback_description_says_no_text_goes_to_it(world: World) -> None:
    assert "no text goes to it" in spec_of(world).parameters["properties"]["callback_phone"]["description"]


def test_the_transfer_description_points_to_the_message_tool_for_a_closed_office(world: World) -> None:
    text = spec_of(world, "transfer_to_front_desk").description
    assert "leave_message" in text
    assert "only during office hours" in text


@pytest.mark.parametrize("moment", [None, AFTER_HOURS, SUNDAY])
def test_the_tool_is_offered_at_every_hour(world: World, moment: datetime | None) -> None:
    if moment:
        world.clock.set(moment)
    assert "leave_message" in [spec.name for spec in world.state.toolbox.specs]


def test_the_tool_is_offered_without_an_office_number(make_world: Callable[..., World]) -> None:
    world = make_world(on_call_number=ON_CALL, front_desk_number="")
    assert "leave_message" in [spec.name for spec in world.state.toolbox.specs]


@pytest.mark.anyio
async def test_a_message_is_saved_for_the_caller_of_the_session(world: World) -> None:
    result = await leave(world)
    assert not result.is_error
    [saved] = messages(world)
    assert (saved.phone, saved.caller_name, saved.topic, saved.status, saved.call_id) == (
        CALLER,
        "Maria Lopez",
        "rent",
        "open",
        "call_test",
    )
    assert saved.body == "I have a question about my rent for December."
    assert saved.callback_phone == ""


@pytest.mark.anyio
async def test_the_result_has_the_reference_how_to_say_it_and_what_happens_next(world: World) -> None:
    result = await leave(world)
    assert result.outcome == "message_left"
    assert result.action is None
    assert "MSG-2001" in result.text
    assert "M S G 2 0 0 1" in result.text
    assert "next business day" in result.text
    assert "Do not promise a time" in result.text
    assert "No text was sent and none will be." in result.text
    assert "the number the caller is calling from" in result.text


@pytest.mark.anyio
async def test_a_call_that_leaves_two_messages_gets_two_references(world: World) -> None:
    context = ctx()
    await leave(world, context=context)
    await leave(world, context=context, topic="complaint", message="Noise from the unit above.")
    assert context.messages == ["MSG-2001", "MSG-2002"]
    assert context.mutations == 2
    assert [saved.topic for saved in messages(world)] == ["rent", "complaint"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "extra",
    [
        {"phone": OTHER},
        {"caller_id": OTHER},
        {"caller": OTHER},
        {"from": OTHER},
        {"sms_phone": OTHER},
        {"recipient": OTHER},
        {"to": OTHER},
        {"phone": ""},
        {"phone": None},
        {"call_id": "call_other"},
    ],
)
async def test_the_caller_id_is_never_taken_from_an_argument(world: World, extra: dict[str, Any]) -> None:
    result = await leave(world, arguments=note(**extra))
    assert not result.is_error
    [saved] = messages(world)
    assert saved.phone == CALLER
    assert saved.call_id == "call_test"
    assert saved.callback_phone == ""
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_a_message_from_a_call_with_a_hidden_number_is_kept_under_no_number(world: World) -> None:
    result = await leave(world, context=ctx(None))
    assert not result.is_error
    [saved] = messages(world)
    assert saved.phone == ""
    assert "hidden" in result.text
    assert "cannot call back" in result.text
    assert "saved all the same" in result.text


@pytest.mark.anyio
async def test_a_hidden_number_with_a_callback_number_can_be_called_back(world: World) -> None:
    result = await leave(world, context=ctx(None), callback_phone="415 555 0111")
    [saved] = messages(world)
    assert (saved.phone, saved.callback_phone) == ("", OTHER)
    assert "gave to call back" in result.text
    assert "cannot call back" not in result.text


@pytest.mark.anyio
async def test_a_callback_number_is_normalised_and_kept_as_a_note(world: World) -> None:
    result = await leave(world, callback_phone="(415) 555-0111")
    [saved] = messages(world)
    assert (saved.phone, saved.callback_phone) == (CALLER, OTHER)
    assert "gave to call back" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("number", ["415", "12345", "call me", "+1415555", "+14155550111999"])
async def test_a_callback_number_that_is_not_complete_is_refused_and_nothing_is_saved(
    world: World, number: str
) -> None:
    context = ctx()
    result = await leave(world, context=context, callback_phone=number)
    assert result.is_error
    assert "not a complete phone number" in result.text
    assert messages(world) == []
    assert context.messages == []
    assert context.mutations == 0


@pytest.mark.anyio
@pytest.mark.parametrize("value", [None, "", "   "])
async def test_an_empty_callback_number_counts_as_none(world: World, value: str | None) -> None:
    result = await leave(world, callback_phone=value)
    assert not result.is_error
    assert messages(world)[0].callback_phone == ""


@pytest.mark.anyio
async def test_no_text_is_sent_for_a_message(world: World) -> None:
    await leave(world, callback_phone="415 555 0111")
    await leave(world, context=ctx(OTHER), message="Another message")
    await leave(world, context=ctx(None), message="A hidden one")
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_the_message_path_never_touches_the_text_gateway(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("A message must not send a text.")

    monkeypatch.setattr(world.state.work_order_sms, "send", boom)
    monkeypatch.setattr(world.state.work_order_sms, "alert", boom)
    monkeypatch.setattr(world.sms, "send", boom)
    result = await leave(world)
    assert not result.is_error


@pytest.mark.anyio
async def test_a_message_makes_no_work_order(world: World) -> None:
    await leave(world)
    with world.state.db.session() as session:
        assert list(session.scalars(select(WorkOrder))) == []


@pytest.mark.anyio
async def test_a_message_does_not_count_against_the_texts_of_a_call(world: World) -> None:
    context = ctx()
    await leave(world, context=context)
    assert context.texts_sent == 0


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["name", "topic", "message"])
async def test_a_missing_argument_is_refused_with_its_name(world: World, key: str) -> None:
    arguments = note()
    del arguments[key]
    result = await leave(world, arguments=arguments)
    assert result.is_error
    assert f"'{key}' is required" in result.text
    assert "call leave_message again" in result.text
    assert messages(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["name", "topic", "message"])
@pytest.mark.parametrize("value", [None, "", "   "])
async def test_an_empty_argument_counts_as_missing(world: World, key: str, value: str | None) -> None:
    result = await leave(world, arguments=note(**{key: value}))
    assert result.is_error
    assert messages(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["name", "topic", "message", "callback_phone"])
@pytest.mark.parametrize("value", [123, True, ["a"], {"a": 1}])
async def test_an_argument_that_is_not_text_is_refused(world: World, key: str, value: object) -> None:
    result = await leave(world, arguments=note(**{key: value}))
    assert result.is_error
    assert f"'{key}' must be text" in result.text
    assert messages(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("topic", ["repairs", "maintenance", "emergency", "lease"])
async def test_a_topic_outside_the_list_is_refused(world: World, topic: str) -> None:
    result = await leave(world, topic=topic)
    assert result.is_error
    assert "leasing, rent, complaint, other" in result.text
    assert messages(world) == []


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["R2", "Maria <b>", "x" * 61, "1234", "Ma---ria"])
async def test_a_name_that_is_not_a_name_is_refused(world: World, name: str) -> None:
    result = await leave(world, name=name)
    assert result.is_error
    assert messages(world) == []


@pytest.mark.anyio
async def test_a_text_over_the_limit_is_refused_with_the_limit_in_the_answer(world: World) -> None:
    result = await leave(world, message="x" * 601)
    assert result.is_error
    assert "600" in result.text
    assert messages(world) == []


@pytest.mark.anyio
async def test_a_very_long_text_is_refused_as_too_long(world: World) -> None:
    result = await leave(world, message="x" * 5000)
    assert result.is_error
    assert "'message' is too long" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("character", ["\n", "\t", "\x00", "\x1b", "\u202e", "\u200b"])
async def test_a_control_character_in_the_text_is_refused(world: World, character: str) -> None:
    result = await leave(world, message=f"Please call{character}me")
    assert result.is_error
    assert "characters that cannot be saved" in result.text
    assert messages(world) == []


@pytest.mark.anyio
async def test_a_text_of_exactly_six_hundred_characters_is_saved(world: World) -> None:
    result = await leave(world, message="y" * 600)
    assert not result.is_error
    assert len(messages(world)[0].body) == 600


@pytest.mark.anyio
async def test_a_refusal_changes_nothing_in_the_call_context(world: World) -> None:
    context = ctx()
    await leave(world, context=context, topic="nonsense")
    assert (context.messages, context.mutations, context.outcome) == ([], 0, None)


@pytest.mark.anyio
async def test_arguments_that_could_not_be_read_are_sent_back_to_the_model(world: World) -> None:
    call = ToolCall("t1", "leave_message", {}, error="The arguments were not valid JSON.")
    result = await world.state.toolbox.run(ctx(), call)
    assert result.is_error
    assert "could not be read" in result.text
    assert messages(world) == []


@pytest.mark.anyio
async def test_an_unknown_argument_is_ignored(world: World) -> None:
    result = await leave(world, arguments=note(priority="urgent", status="handled"))
    assert not result.is_error
    assert messages(world)[0].status == "open"


@pytest.mark.anyio
async def test_the_sixth_message_from_one_number_in_an_hour_is_refused(world: World) -> None:
    for number in range(5):
        assert not (await leave(world, message=f"Message {number}")).is_error
    context = ctx()
    result = await leave(world, context=context, message="One more")
    assert result.is_error
    assert "no new message was saved" in result.text
    assert "Do not try again" in result.text
    assert len(messages(world)) == 5
    assert (context.messages, context.mutations, context.outcome) == ([], 0, None)


@pytest.mark.anyio
async def test_a_refused_message_sends_no_text(world: World) -> None:
    for number in range(6):
        await leave(world, message=f"Message {number}")
    assert world.sms.requests == []


@pytest.mark.anyio
async def test_another_number_may_still_leave_a_message_after_the_limit(world: World) -> None:
    for number in range(5):
        await leave(world, message=f"Message {number}")
    assert not (await leave(world, context=ctx(OTHER))).is_error


@pytest.mark.anyio
async def test_callers_with_a_hidden_number_share_the_limit(world: World) -> None:
    for number in range(5):
        assert not (await leave(world, context=ctx(None, f"call_{number}"), message=f"Hidden {number}")).is_error
    result = await leave(world, context=ctx(None, "call_9"), message="Hidden again")
    assert result.is_error
    assert "no new message was saved" in result.text


@pytest.mark.anyio
async def test_the_limit_follows_the_setting(make_world: Callable[..., World]) -> None:
    world = make_world(max_messages_per_number_per_hour=1)
    assert not (await leave(world)).is_error
    assert (await leave(world)).is_error


@pytest.mark.anyio
async def test_the_limit_ends_after_an_hour(world: World) -> None:
    for number in range(5):
        await leave(world, message=f"Message {number}")
    assert (await leave(world)).is_error
    world.clock.advance(hours=1, minutes=1)
    assert not (await leave(world)).is_error


@pytest.mark.anyio
async def test_a_storage_failure_gives_the_model_a_plain_apology_and_leaks_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(**kwargs: object) -> None:
        raise RuntimeError("database is down for +14155550100")

    monkeypatch.setattr(world.state.office_messages, "create", broken)
    result = await leave(world)
    assert result.is_error
    assert "problem on our side" in result.text
    assert "+14155550100" not in result.text
    assert "database is down" not in result.text


@pytest.mark.anyio
async def test_the_tool_works_after_hours_and_on_a_closed_day(world: World) -> None:
    for moment in (AFTER_HOURS, SUNDAY):
        world.clock.set(moment)
        assert not (await leave(world, context=ctx(OTHER, f"call_{moment.day}"))).is_error
    assert len(messages(world)) == 2


@pytest.mark.anyio
async def test_the_tool_also_works_during_office_hours(world: World) -> None:
    assert world.state.schedule.is_open(world.clock.now())
    assert not (await leave(world)).is_error


@pytest.mark.anyio
async def test_the_closed_office_refusal_sends_the_model_to_leave_message(world: World) -> None:
    world.clock.set(AFTER_HOURS)
    result = await world.state.toolbox.run(ctx(), ToolCall("t1", "transfer_to_front_desk", {}))
    assert result.is_error
    assert "leave_message" in result.text
    assert "Take a message" in result.text
    assert "report_issue" in result.text


@pytest.mark.anyio
async def test_a_transfer_that_does_not_connect_offers_the_message_tool(world: World) -> None:
    result = await world.state.toolbox.run(ctx(), ToolCall("t1", "transfer_to_front_desk", {}))
    assert result.transfer is not None
    assert result.transfer.number == FRONT_DESK
    assert "did not pick up" in result.transfer.failed_text
    assert "leave_message" in result.transfer.failed_text


@pytest.mark.anyio
async def test_the_unknown_tool_answer_lists_the_message_tool(world: World) -> None:
    result = await world.state.toolbox.run(ctx(), ToolCall("t1", "read_messages", {}))
    assert result.is_error
    assert "leave_message" in result.text


@pytest.mark.anyio
async def test_there_is_no_tool_that_reads_a_message_back(world: World) -> None:
    await leave(world)
    for name in ("read_messages", "list_messages", "get_message", "check_my_message", "check_my_messages"):
        result = await world.state.toolbox.run(ctx(), ToolCall("t1", name, {"reference": "MSG-2001"}))
        assert result.is_error
        assert "There is no tool called" in result.text
    assert [spec.name for spec in world.state.toolbox.specs if "message" in spec.name] == ["leave_message"]
