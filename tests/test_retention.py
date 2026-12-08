from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from receptionist import main
from receptionist.config import Settings
from receptionist.models import Appointment, Call, CallEvent, CallTurn

from .conftest import CALLER, World


def make_call(world: World, call_id: str, *, days_ago: float, ended: bool = True) -> None:
    """A call that started and, unless `ended` is false, ended `days_ago` days before the clock's current time."""
    now = world.clock.now()
    world.clock.set(now - timedelta(days=days_ago))
    log = world.state.call_log
    log.session_started(call_id, f"vs_{call_id}", CALLER, None, world.clock.now())
    log.add_turn(call_id, "caller", "My name is Maria and my number is on file.")
    log.add_turn(call_id, "agent", "Thanks Maria, you are booked.")
    if ended:
        log.session_ended(call_id, "caller_hung_up", 60_000)
    world.clock.set(now)


def counts(world: World) -> dict[str, int]:
    with world.state.db.session() as session:
        return {
            model.__name__: session.scalar(select(func.count()).select_from(model)) or 0
            for model in (Call, CallTurn, CallEvent)
        }


def call_ids(world: World) -> set[str]:
    with world.state.db.session() as session:
        return set(session.scalars(select(Call.id)))


def test_prune_removes_old_ended_calls_with_their_turns_and_events(world: World) -> None:
    make_call(world, "old", days_ago=40)
    make_call(world, "recent", days_ago=5)
    before = counts(world)

    removed = world.state.call_log.prune(world.clock.now() - timedelta(days=30))

    assert removed == 1
    assert call_ids(world) == {"recent"}
    after = counts(world)
    assert after["CallTurn"] == before["CallTurn"] // 2
    assert after["CallEvent"] == before["CallEvent"] // 2


def test_prune_never_touches_a_call_that_has_not_ended(world: World) -> None:
    make_call(world, "stuck", days_ago=90, ended=False)
    make_call(world, "old", days_ago=90)

    world.state.call_log.prune(world.clock.now() - timedelta(days=30))

    assert call_ids(world) == {"stuck"}


def test_prune_deletes_oldest_first_and_honors_the_batch_size(world: World) -> None:
    for index in range(5):
        make_call(world, f"call_{index}", days_ago=100 - index)
    cutoff = world.clock.now() - timedelta(days=30)

    assert world.state.call_log.prune_batch(cutoff, batch=2) == 2
    assert call_ids(world) == {"call_2", "call_3", "call_4"}

    assert world.state.call_log.prune(cutoff, batch=2) == 3
    assert call_ids(world) == set()


def test_prune_leaves_appointments_alone(world: World) -> None:
    make_call(world, "old", days_ago=40)
    with world.state.db.session() as session:
        start = world.clock.now() - timedelta(days=39)
        session.add(
            Appointment(
                id="appt_old",
                phone=CALLER,
                sms_phone=CALLER,
                customer_name="Maria",
                service="Checkup and cleaning",
                starts_at=start,
                ends_at=start + timedelta(hours=1),
                status="completed",
                call_id="old",
            )
        )
        session.commit()

    world.state.call_log.prune(world.clock.now() - timedelta(days=30))

    assert call_ids(world) == set()
    with world.state.db.session() as session:
        assert session.get(Appointment, "appt_old") is not None


def test_retention_of_zero_keeps_everything(make_world: Callable[..., World]) -> None:
    world = make_world(call_retention_days=0)
    make_call(world, "ancient", days_ago=3000)

    asyncio.run(main._prune_forever(world.state, repeat=False))

    assert call_ids(world) == {"ancient"}


def test_the_pruner_applies_the_configured_retention(make_world: Callable[..., World]) -> None:
    world = make_world(call_retention_days=30)
    make_call(world, "old", days_ago=31)
    make_call(world, "recent", days_ago=29)
    make_call(world, "in_progress", days_ago=45, ended=False)

    asyncio.run(main._prune_forever(world.state, repeat=False))

    assert call_ids(world) == {"recent", "in_progress"}


@pytest.mark.parametrize("value", [-1, 3651])
def test_retention_days_are_validated(value: int) -> None:
    with pytest.raises(ValueError, match="retention"):
        Settings(_env_file=None, call_retention_days=value)
