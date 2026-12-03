"""What serverless mode needs from the state below the route: the call log, the database and the Sent client."""

from __future__ import annotations

import os
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, inspect

from receptionist.calls import SessionInfo
from receptionist.config import normalize_database_url
from receptionist.db import Database
from receptionist.models import Base
from receptionist.sentclient import AgentInfo, AgentSpec, SentClient, agent_body

from .conftest import CALLER, START, Env, FakePort, World, _reset
from .dialer import SIGNING_SECRET
from .sentapi import AGENT_ID, agent, ok
from .standin import StandIn
from .test_static_assets import run_format

SERVE = {"voice_mode": "serve", "sent_voice_signing_secret": SIGNING_SECRET}
EXTERNAL = os.environ.get("TEST_DATABASE_URL", "")


def info(session: str = "vs_1", call_id: str = "call_1") -> SessionInfo:
    return SessionInfo(call_id, session, CALLER, "+14155550123", START)


@pytest.mark.anyio
async def test_the_count_of_active_calls_comes_from_the_call_log_in_serve_mode(make_world: Any) -> None:
    world: World = make_world(**SERVE)
    assert world.state.active_calls() == 0
    log = world.state.call_log
    log.session_started("call_1", "vs_1", CALLER, None, START)
    assert world.state.active_calls() == 1
    assert world.state.manager.active == 0
    log.session_ended("call_1", "caller_hung_up", 1000)
    assert world.state.active_calls() == 0


@pytest.mark.anyio
async def test_a_call_that_was_cut_off_stops_counting_when_sent_reports_it(make_env: Any) -> None:
    env: Env = make_env(**SERVE)
    env.state.call_log.session_started("call_1", "vs_1", CALLER, None, env.clock.now())
    assert env.state.active_calls() == 1
    response = env.call_event("call.completed", "call_1", duration_seconds=270)
    assert response.status_code == 200
    assert env.state.active_calls() == 0
    assert env.state.call_log.detail("call_1")[0].status == "completed"  # type: ignore[index]


@pytest.mark.anyio
async def test_a_call_that_nobody_ended_ages_out_of_the_count(make_world: Any) -> None:
    world: World = make_world(**SERVE)
    world.state.call_log.session_started("call_1", "vs_1", CALLER, None, START)
    assert world.state.active_calls() == 1
    world.clock.advance(seconds=270 + 119)
    assert world.state.active_calls() == 1
    world.clock.advance(seconds=2)
    assert world.state.active_calls() == 0


@pytest.mark.anyio
async def test_connect_mode_still_counts_its_own_calls(world: World) -> None:
    world.state.call_log.session_started("call_9", "vs_9", CALLER, None, START)
    assert world.state.active_calls() == 0
    await world.state.manager.start(FakePort(), info())
    assert world.state.active_calls() == 1
    await world.state.manager.end("vs_1", "caller_hung_up")
    assert world.state.active_calls() == 0


@pytest.mark.anyio
async def test_a_session_id_is_known_once_a_call_ran_under_it(world: World) -> None:
    log = world.state.call_log
    assert not log.session_known("vs_1")
    log.session_started("call_1", "vs_1", CALLER, None, START)
    assert log.session_known("vs_1")
    assert not log.session_known("vs_2")


@pytest.mark.anyio
async def test_a_call_row_from_a_webhook_alone_does_not_make_its_session_known(env: Env) -> None:
    assert env.call_event("call.initiated", "call_5").status_code == 200
    assert not env.state.call_log.session_known("vs_5")


@pytest.mark.anyio
async def test_a_lost_call_can_carry_its_own_reason(world: World) -> None:
    await world.state.manager.start(FakePort(), info())
    await world.state.manager.lost("vs_1", "shutdown")
    record = world.state.call_log.detail("call_1")
    assert record is not None
    assert (record[0].end_reason, record[0].status) == ("shutdown", "failed")


def test_the_assistant_starts_to_end_a_call_before_the_limit_of_the_agent(make_world: Any) -> None:
    assert make_world(**SERVE).state.manager.limits().max_call_seconds == 250
    assert make_world().state.manager.limits().max_call_seconds == 600
    assert make_world(max_call_seconds=300, **SERVE).state.manager.limits().max_call_seconds == 280


def test_the_agent_body_carries_the_websocket_url_only_when_there_is_one() -> None:
    spec = AgentSpec("Clinic", "emma", "en-US", 270, 5, "+14155550199")
    assert "websocket_url" not in agent_body(spec)
    with_url = AgentSpec("Clinic", "emma", "en-US", 270, 5, None, "wss://clinic.example.com/voice/ws")
    assert agent_body(with_url)["websocket_url"] == "wss://clinic.example.com/voice/ws"


def test_the_signing_secret_is_read_from_a_create_answer_and_kept_out_of_the_repr() -> None:
    standin = StandIn().start()
    try:
        body = agent(websocket_url="wss://clinic.example.com/voice/ws", signing_secret=SIGNING_SECRET)
        standin.on("POST", "/v3/voice/agents", ok(body, 201))
        standin.on("GET", f"/v3/voice/agents/{AGENT_ID}", ok(agent(websocket_url="wss://clinic.example.com/voice/ws")))
        client = SentClient("key", base_url=standin.url)
        created = client.create_agent(
            AgentSpec("Clinic", "emma", "en-US", 270, 5, None, "wss://clinic.example.com/voice/ws")
        )
        assert created.signing_secret == SIGNING_SECRET
        assert SIGNING_SECRET not in repr(created)
        assert client.get_agent(AGENT_ID).signing_secret is None
    finally:
        standin.stop()


def test_an_update_that_dials_in_again_sends_an_explicit_null() -> None:
    standin = StandIn().start()
    try:
        standin.on("PATCH", f"/v3/voice/agents/{AGENT_ID}", ok(agent()))
        client = SentClient("key", base_url=standin.url)
        client.update_agent(AGENT_ID, AgentSpec("Clinic", "emma", "en-US", 600, 5, None, None, True))
        sent = standin.sent("PATCH", f"/v3/voice/agents/{AGENT_ID}")[0].body
        assert "websocket_url" in sent
        assert sent["websocket_url"] is None
    finally:
        standin.stop()


def test_rotating_the_secret_returns_the_new_one() -> None:
    standin = StandIn().start()
    try:
        standin.on("POST", f"/v3/voice/agents/{AGENT_ID}/rotate-secret", ok({"signing_secret": SIGNING_SECRET}))
        assert SentClient("key", base_url=standin.url).rotate_agent_secret(AGENT_ID) == SIGNING_SECRET
        standin.on("POST", f"/v3/voice/agents/{AGENT_ID}/rotate-secret", ok({}))
        with pytest.raises(RuntimeError, match="signing secret"):
            SentClient("key", base_url=standin.url).rotate_agent_secret(AGENT_ID)
    finally:
        standin.stop()


def test_agent_info_has_no_secret_by_default() -> None:
    assert AgentInfo("a", "n", "text").signing_secret is None


def test_a_serverless_database_makes_its_tables_on_first_use(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path}/lazy.db"
    database = Database(url, serverless=True)
    try:
        assert inspect(database.engine).get_table_names() == []
        with database.session() as session:
            assert session.connection() is not None
        assert set(Base.metadata.tables) <= set(inspect(database.engine).get_table_names())
        database.ensure_schema()
    finally:
        database.dispose()


def test_a_regular_database_still_makes_its_tables_at_once(tmp_path: Path) -> None:
    database = Database(f"sqlite:///{tmp_path}/eager.db")
    try:
        assert set(Base.metadata.tables) <= set(inspect(database.engine).get_table_names())
    finally:
        database.dispose()


@pytest.mark.skipif(not EXTERNAL, reason="TEST_DATABASE_URL does not point at Postgres")
def test_postgres_instances_that_start_together_create_the_schema_without_a_race() -> None:
    url = normalize_database_url(EXTERNAL)
    _reset(url)
    errors: list[BaseException] = []
    databases = [Database(url, serverless=True) for _ in range(8)]
    barrier = threading.Barrier(len(databases))

    def start(database: Database) -> None:
        try:
            barrier.wait()
            with database.session() as session:
                session.connection()
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=start, args=(database,)) for database in databases]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        engine = create_engine(url)
        assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
        engine.dispose()
    finally:
        for database in databases:
            database.dispose()
        _reset(url)


@pytest.mark.skipif(not EXTERNAL, reason="TEST_DATABASE_URL does not point at Postgres")
def test_postgres_serverless_pool_keeps_working_after_the_schema_exists() -> None:
    url = normalize_database_url(EXTERNAL)
    _reset(url)
    first = Database(url, serverless=True)
    second = Database(url, serverless=True)
    try:
        first.ensure_schema()
        second.ensure_schema()
        with second.session() as session:
            assert session.connection().dialect.name == "postgresql"
        assert first.engine.pool.size() == 2  # type: ignore[attr-defined]
    finally:
        first.dispose()
        second.dispose()
        _reset(url)


def test_the_dialled_state_is_labelled_for_the_admin_page() -> None:
    expression = "[f.agentTone('serving'), f.agentLabel('serving'), f.agentLabel('connected')]"
    assert run_format(expression) == ["good", "Sent dials this app", "Agent connected"]


def test_a_call_that_started_long_ago_is_not_active_even_if_it_never_ended(make_world: Any) -> None:
    world: World = make_world(**SERVE)
    world.state.call_log.session_started("call_1", "vs_1", CALLER, None, START - timedelta(days=1))
    assert world.state.active_calls() == 0
