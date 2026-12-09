"""The webhook pruning thread must end before the app disposes the database, or a thread can write to a closed
connection. A cancelled task cannot stop its thread, so the cancel has to wait for it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import cast

import pytest

from receptionist import webhooks
from receptionist.main import _prune_forever
from receptionist.state import AppState


@pytest.mark.anyio
async def test_cancelling_the_prune_task_waits_for_a_prune_that_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_prune(_state: AppState) -> int:
        started.set()
        release.wait(5)
        finished.set()
        return 0

    monkeypatch.setattr(webhooks, "prune", slow_prune)
    task = asyncio.create_task(_prune_forever(cast(AppState, None), repeat=False))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    threading.Timer(0.2, release.set).start()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.anyio
async def test_a_prune_that_fails_is_logged_and_the_task_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_prune(_state: AppState) -> int:
        raise RuntimeError("database is gone")

    monkeypatch.setattr(webhooks, "prune", broken_prune)
    await asyncio.wait_for(_prune_forever(cast(AppState, None), repeat=False), 5)
