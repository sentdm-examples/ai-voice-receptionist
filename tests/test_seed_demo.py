"""The demo seed script must keep working, because the README screenshots depend on it."""

from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed_demo.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_demo", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_seed_builds_a_believable_day(tmp_path: Path) -> None:
    path = tmp_path / "demo.db"
    asyncio.run(load_script().seed(path))
    with sqlite3.connect(path) as db:
        outcomes = dict(db.execute("select coalesce(outcome, 'none'), count(*) from calls group by 1").fetchall())
        texts = dict(db.execute("select sms_status, count(*) from appointments group by 1").fetchall())
        statuses = dict(db.execute("select status, count(*) from appointments group by 1").fetchall())
        anonymous = db.execute("select count(*) from calls where from_number is null").fetchone()[0]
        events = db.execute("select count(*) from webhook_events where applied = 1").fetchone()[0]
        busy = db.execute(
            "select count(*) from call_turns where speaker = 'agent' and text like 'We are very busy%'"
        ).fetchone()[0]
    assert outcomes == {"booked": 5, "rescheduled": 1, "cancelled": 1, "transferred": 3, "none": 1}
    assert statuses == {"booked": 4, "cancelled": 1}
    assert texts["failed"] == 1
    assert texts["delivered"] == 3
    assert anonymous == 1
    assert busy == 1
    assert events > 30
