from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from receptionist import main, webhooks
from receptionist.config import Settings
from receptionist.models import Call, CallEvent, CallTurn, OfficeMessage, WorkOrder

from .conftest import CALLER, World


def make_call(world: World, call_id: str, *, days_ago: float, ended: bool = True) -> None:
    """A call that started and, unless `ended` is false, ended `days_ago` days before the clock's current time."""
    now = world.clock.now()
    world.clock.set(now - timedelta(days=days_ago))
    log = world.state.call_log
    log.session_started(call_id, f"vs_{call_id}", CALLER, None, world.clock.now())
    log.add_turn(call_id, "caller", "The kitchen sink in unit 4B is leaking.")
    log.add_turn(call_id, "agent", "Thanks, I have opened a ticket for the leak.")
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


def test_prune_keeps_the_work_orders_and_office_messages_of_a_deleted_call(world: World) -> None:
    make_call(world, "old", days_ago=40)
    with world.state.db.session() as session:
        order = WorkOrder(
            phone=CALLER,
            callback_phone=CALLER,
            tenant_name="Maria",
            unit="4B",
            category="Plumbing",
            urgency="routine",
            action="ticket",
            description="Kitchen sink leaks under the cabinet.",
            call_id="old",
        )
        message = OfficeMessage(
            phone=CALLER, caller_name="Maria", topic="rent", body="Rent receipt, please.", call_id="old"
        )
        session.add_all([order, message])
        session.commit()
        order_id, message_id = order.id, message.id

    world.state.call_log.prune(world.clock.now() - timedelta(days=30))

    assert call_ids(world) == set()
    with world.state.db.session() as session:
        kept_order = session.get(WorkOrder, order_id)
        assert kept_order is not None
        assert kept_order.call_id == "old"
        kept_message = session.get(OfficeMessage, message_id)
        assert kept_message is not None
        assert kept_message.call_id == "old"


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


@pytest.mark.anyio
async def test_cancelling_the_pruner_waits_for_a_call_prune_that_is_running(
    make_world: Callable[..., World], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call prune runs in the same shielded thread as the webhook prune, so shutdown never disposes the database
    under it."""
    world = make_world(call_retention_days=30)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_prune(_state: object) -> int:
        started.set()
        release.wait(5)
        finished.set()
        return 0

    monkeypatch.setattr(main, "_prune_calls", slow_prune)
    task = asyncio.create_task(main._prune_forever(world.state, repeat=False))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    threading.Timer(0.2, release.set).start()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.anyio
async def test_a_failing_webhook_prune_still_prunes_old_calls(
    make_world: Callable[..., World], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = make_world(call_retention_days=30)
    make_call(world, "old", days_ago=31)

    def broken(_state: object) -> int:
        raise RuntimeError("webhook table is locked")

    monkeypatch.setattr(webhooks, "prune", broken)
    await main._prune_forever(world.state, repeat=False)

    assert call_ids(world) == set()
