"""The demo seed script must keep working, because the README screenshots depend on it."""

from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient

from receptionist.main import build_state, create_app

from .conftest import FRONT_DESK, PASSWORD, FakeSms, healthy_admin, make_settings

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed_demo.py"

FICTIONAL_NUMBERS = {f"+141555501{n:02d}" for n in range(100)}


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_demo", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def query(path: Path, sql: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(path) as db:
        return db.execute(sql).fetchall()


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("seed") / "demo.db"
    asyncio.run(load_script().seed(path))
    return path


def test_the_seed_has_a_few_tickets_of_each_urgency(seeded: Path) -> None:
    counts = dict(query(seeded, "select urgency, count(*) from work_orders group by 1"))
    assert counts == {"emergency": 2, "urgent": 2, "routine": 3}


def test_the_seed_has_one_ticket_for_the_office_and_one_failed_text(seeded: Path) -> None:
    assert query(seeded, "select unit, needs_office_reason from work_orders where needs_office = 1") == [
        ("6C", "The transfer to the on-call team did not connect.")
    ]
    assert query(seeded, "select unit from work_orders where sms_status = 'failed'") == [("2B",)]


def test_the_seed_has_tickets_in_several_statuses(seeded: Path) -> None:
    statuses = dict(query(seeded, "select status, count(*) from work_orders group by 1"))
    assert statuses == {"open": 4, "in_progress": 1, "scheduled": 1, "resolved": 1}


def test_a_second_call_about_the_same_problem_joined_the_ticket(seeded: Path) -> None:
    [(description, count)] = query(seeded, "select description, count(*) from work_orders where unit = '2A'")
    assert count == 1
    assert "Heat still out and getting colder" in str(description)


def test_the_seed_calls_have_their_outcomes_and_transcripts(seeded: Path) -> None:
    outcomes = dict(query(seeded, "select coalesce(outcome, 'none'), count(*) from calls group by 1"))
    assert outcomes == {"transferred": 2, "reported": 7, "checked": 1, "message_left": 3}
    assert query(seeded, "select count(*) from call_turns where speaker = 'tool'")[0][0] > 10
    assert query(seeded, "select count(*) from webhook_events where applied = 1")[0][0] > 20


def test_the_seed_uses_only_fictional_numbers_and_the_fictional_company(seeded: Path) -> None:
    numbers = {row[0] for row in query(seeded, "select from_number from calls where from_number is not null")}
    numbers |= {row[0] for row in query(seeded, "select phone from work_orders")}
    assert numbers <= FICTIONAL_NUMBERS
    names = {row[0] for row in query(seeded, "select tenant_name from work_orders")}
    assert names == {
        "Grace Nguyen",
        "Dana Whitfield",
        "Elena Ruiz",
        "Hannah Cole",
        "Marcus Hill",
        "Tom Becker",
        "Liam Walker",
    }


def test_the_seeded_database_opens_in_the_app_with_emergencies_first(seeded: Path) -> None:
    settings = make_settings(f"sqlite:///{seeded}")
    state = build_state(settings, gateway=FakeSms(), admin=healthy_admin())
    try:
        client = TestClient(create_app(settings, state=state))
        with client:
            client.post("/api/admin/login", json={"password": PASSWORD})
            rows = client.get("/api/admin/work-orders").json()
            summary = client.get("/api/admin/summary").json()
    finally:
        state.db.dispose()
    assert [row["urgency"] for row in rows] == ["emergency"] * 2 + ["urgent"] * 2 + ["routine"] * 3
    assert summary["emergenciesOpen"] == 1
    assert summary["needsOffice"] == 1
    assert summary["textsFailed"] == 1
    assert summary["openWorkOrders"] == 6
    assert FRONT_DESK not in str(rows)


def test_the_seed_refuses_to_overwrite_a_database(
    seeded: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["seed_demo.py", "--db", str(seeded)])
    with pytest.raises(SystemExit) as caught:
        load_script().main()
    assert caught.value.code == 2
    assert "already exists" in capsys.readouterr().err


def test_serving_needs_a_database_that_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["seed_demo.py", "--db", str(tmp_path / "none.db"), "--serve"])
    with pytest.raises(SystemExit) as caught:
        load_script().main()
    assert caught.value.code == 2
    assert "does not exist" in capsys.readouterr().err


def test_the_script_seeds_the_database_and_prints_the_serve_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "from-main.db"
    monkeypatch.setattr("sys.argv", ["seed_demo.py", "--db", str(path)])
    assert load_script().main() == 0
    assert f"python scripts/seed_demo.py --db {path} --serve" in capsys.readouterr().out
    assert query(path, "select count(*) from work_orders")[0][0] == 7


def test_the_demo_clock_and_the_front_desk_are_the_ones_the_readme_names() -> None:
    script = load_script()
    assert script.PASSWORD == "preview-only"
    assert make_settings("sqlite://").business_name == "Cedar Court Apartments"
    assert FRONT_DESK == "+14155550199"


def test_the_demo_server_stand_ins_make_readiness_all_ok(seeded: Path) -> None:
    settings, state = load_script().served_state(seeded)
    try:
        with TestClient(create_app(settings, state=state)) as client:
            client.post("/api/admin/login", json={"password": settings.admin_password})
            readiness = client.get("/api/admin/readiness").json()
    finally:
        state.db.dispose()
    problems = [(check["id"], check["status"]) for check in readiness["checks"] if check["status"] != "ok"]
    assert problems == []
    assert readiness["status"] == "ok"
    ids = {check["id"] for check in readiness["checks"]}
    assert {"on_call", "sms_template_update", "sms_template_alert"} <= ids


def test_the_seed_has_three_messages_about_leasing_rent_and_a_complaint(seeded: Path) -> None:
    rows = query(seeded, "select topic, caller_name, status from office_messages order by id")
    assert rows == [
        ("rent", "Owen Park", "handled"),
        ("leasing", "Priya Shah", "open"),
        ("complaint", "Samuel Okoye", "open"),
    ]


def test_the_seed_messages_are_on_calls_that_exist_and_left_a_message(seeded: Path) -> None:
    rows = query(
        seeded,
        "select m.call_id, c.outcome, c.from_number, m.phone from office_messages m join calls c on c.id = m.call_id"
        " order by m.id",
    )
    assert [row[:2] for row in rows] == [
        ("call_c0a10002", "message_left"),
        ("call_c0a1000c", "message_left"),
        ("call_c0a1000d", "message_left"),
    ]
    assert all(row[2] == row[3] for row in rows)


def test_the_seed_messages_use_only_fictional_numbers(seeded: Path) -> None:
    numbers = {row[0] for row in query(seeded, "select phone from office_messages")}
    numbers |= {
        row[0] for row in query(seeded, "select callback_phone from office_messages where callback_phone != ''")
    }
    assert numbers
    assert numbers <= FICTIONAL_NUMBERS


def test_the_seed_messages_have_their_text_and_one_callback_number(seeded: Path) -> None:
    callbacks = [row[0] for row in query(seeded, "select callback_phone from office_messages order by id")]
    assert callbacks == ["+14155550133", "", ""]
    bodies = [row[0] for row in query(seeded, "select body from office_messages order by id")]
    assert all(0 < len(body) <= 600 for body in bodies)


def test_the_seeded_database_shows_the_messages_in_the_app(seeded: Path) -> None:
    settings = make_settings(f"sqlite:///{seeded}")
    state = build_state(settings, gateway=FakeSms(), admin=healthy_admin())
    try:
        with TestClient(create_app(settings, state=state)) as client:
            client.post("/api/admin/login", json={"password": PASSWORD})
            listed = client.get("/api/admin/messages").json()
            summary = client.get("/api/admin/summary").json()
            detail = client.get("/api/admin/calls/call_c0a10002").json()
            message = client.get("/api/admin/messages/MSG-2002").json()
    finally:
        state.db.dispose()
    assert [(row["reference"], row["status"]) for row in listed] == [
        ("MSG-2003", "open"),
        ("MSG-2002", "open"),
        ("MSG-2001", "handled"),
    ]
    assert summary["openMessages"] == 2
    assert [m["reference"] for m in detail["messages"]] == ["MSG-2001"]
    assert detail["outcome"] == "message_left"
    assert "two bedroom" in message["body"]


def test_the_seed_script_main_makes_three_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "messages.db"
    monkeypatch.setattr("sys.argv", ["seed_demo.py", "--db", str(path)])
    assert load_script().main() == 0
    assert query(path, "select count(*) from office_messages")[0][0] == 3
