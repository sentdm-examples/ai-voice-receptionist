from __future__ import annotations

import asyncio
import os
import signal
import socket
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest
from sentdm_voice_agents import Refused

from receptionist.config import Settings
from receptionist.runner import REFUSED_DELAY_SECONDS, backoff, missing_setting, serve, supervise
from receptionist.voice import AgentStatus

from .conftest import AGENT_ID
from .voice_server import voice_server


class FakeAgent:
    """An agent whose run() does what the test scripted: raise, return, or wait to be stopped."""

    def __init__(self, behaviour: BaseException | str | None) -> None:
        self.behaviour = behaviour
        self.stopped = asyncio.Event()
        self.runs = 0

    async def run(self) -> None:
        self.runs += 1
        if isinstance(self.behaviour, BaseException):
            raise self.behaviour
        if self.behaviour == "wait":
            await self.stopped.wait()

    def stop(self) -> None:
        self.stopped.set()


class Waits:
    def __init__(self, stop: asyncio.Event, stop_after: int) -> None:
        self.delays: list[float] = []
        self.stop = stop
        self.stop_after = stop_after

    async def __call__(self, _stop: asyncio.Event, seconds: float) -> None:
        self.delays.append(seconds)
        if len(self.delays) >= self.stop_after:
            self.stop.set()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.anyio
async def test_a_run_that_ends_is_restarted_with_growing_delays() -> None:
    stop = asyncio.Event()
    waits = Waits(stop, 4)
    agents = [
        FakeAgent(RuntimeError("boom")),
        FakeAgent(RuntimeError("boom")),
        FakeAgent(None),
        FakeAgent(RuntimeError("x")),
    ]
    made: list[FakeAgent] = []

    def make() -> FakeAgent:
        agent = agents[len(made)]
        made.append(agent)
        return agent

    status = AgentStatus()
    await supervise(make, status, stop, wait=waits)
    assert waits.delays == [1.0, 2.0, 4.0, 8.0]
    assert len(made) == 4
    assert status.state == "stopped"


@pytest.mark.anyio
async def test_a_refusal_is_shown_on_the_status_and_retried_after_a_long_pause() -> None:
    stop = asyncio.Event()
    waits = Waits(stop, 1)
    status = AgentStatus()
    seen: list[str] = []

    async def record(_stop: asyncio.Event, seconds: float) -> None:
        seen.append(status.state + ": " + status.detail)
        await waits(_stop, seconds)

    agent = FakeAgent(Refused(403, "voice is not enabled for the account, or the key does not own the agent"))
    await supervise(lambda: agent, status, stop, wait=record)
    assert waits.delays == [REFUSED_DELAY_SECONDS]
    assert seen == [
        "refused: Sent refused the connection (403): voice is not enabled for the account, "
        "or the key does not own the agent."
    ]


@pytest.mark.anyio
async def test_stopping_stops_the_agent_and_marks_the_status() -> None:
    stop = asyncio.Event()
    agent = FakeAgent("wait")
    status = AgentStatus()
    task = asyncio.create_task(supervise(lambda: agent, status, stop))
    for _ in range(100):
        if agent.runs:
            break
        await asyncio.sleep(0.01)
    assert status.state == "connecting"
    stop.set()
    await asyncio.wait_for(task, 5)
    assert agent.stopped.is_set()
    assert status.state == "stopped"


@pytest.mark.anyio
async def test_the_backoff_resets_after_a_healthy_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("receptionist.runner.HEALTHY_SECONDS", 0.0)
    stop = asyncio.Event()
    waits = Waits(stop, 3)
    agents = [FakeAgent(RuntimeError("a")), FakeAgent(RuntimeError("b")), FakeAgent(RuntimeError("c"))]
    made: list[FakeAgent] = []

    def make() -> FakeAgent:
        made.append(agents[len(made)])
        return made[-1]

    await supervise(make, AgentStatus(), stop, wait=waits)
    assert waits.delays == [1.0, 1.0, 1.0]


@pytest.mark.parametrize(("attempt", "delay"), [(0, 1.0), (1, 2.0), (3, 8.0), (6, 60.0), (20, 60.0)])
def test_the_backoff_doubles_up_to_a_minute(attempt: int, delay: float) -> None:
    assert backoff(attempt) == delay


@pytest.mark.parametrize(
    ("overrides", "phrase"),
    [
        ({"sent_dm_api_key": ""}, "SENT_DM_API_KEY"),
        ({"sent_voice_agent_id": ""}, "agent create"),
        ({"llm_api_key": ""}, "LLM_API_KEY"),
    ],
)
def test_the_agent_needs_a_key_an_agent_id_and_a_model_key(overrides: dict[str, str], phrase: str) -> None:
    values: dict[str, Any] = {"sent_dm_api_key": "k", "sent_voice_agent_id": AGENT_ID, "llm_api_key": "l", **overrides}
    assert phrase in (missing_setting(Settings(_env_file=None, **values)) or "")
    assert (
        missing_setting(Settings(_env_file=None, sent_dm_api_key="k", sent_voice_agent_id=AGENT_ID, llm_api_key="l"))
        is None
    )


async def wait_for_health(port: int) -> None:
    async with httpx.AsyncClient() as client:
        for _ in range(300):
            try:
                if (await client.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200:
                    return
            except httpx.HTTPError:
                await asyncio.sleep(0.02)
    raise AssertionError("The web server never became healthy.")


@pytest.mark.anyio
async def test_the_app_and_the_agent_run_in_one_loop_and_stop_on_sigterm(tmp_path: Path) -> None:
    port = free_port()
    async with voice_server() as sent:
        settings = Settings(
            _env_file=None,
            database_url=f"sqlite:///{tmp_path}/run.db",
            sent_dm_api_key="k",
            sent_voice_agent_id=AGENT_ID,
            sent_voice_url=sent.url,
            llm_api_key="l",
            port=port,
            admin_password="a long enough password",
        )
        main = asyncio.create_task(serve(settings))
        await wait_for_health(port)
        peer = await sent.accept()
        await peer.ready()
        await peer.start_session()
        greeting = await peer.expect("agent.say")
        assert "Cedar Court Apartments" in greeting["text"]
        async with httpx.AsyncClient() as client:
            config = (await client.get(f"http://127.0.0.1:{port}/api/config")).json()
        assert config["businessName"] == "Cedar Court Apartments"
        os.kill(os.getpid(), signal.SIGTERM)
        assert await asyncio.wait_for(main, 20) == 0
        await asyncio.wait_for(peer.connection.wait_closed(), 5)
        assert peer.connection.close_code == 1000
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1)


@pytest.mark.anyio
async def test_without_voice_settings_only_the_web_app_runs(tmp_path: Path) -> None:
    port = free_port()
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path}/run.db", port=port)
    main = asyncio.create_task(serve(settings))
    await wait_for_health(port)
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(main, 20) == 0


@pytest.mark.anyio
async def test_a_busy_port_ends_with_a_plain_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path}/run.db", port=port)
        code = await asyncio.wait_for(serve(settings), 20)
    assert code != 0
    assert f"could not start on 127.0.0.1:{port}" in capsys.readouterr().err


@pytest.mark.anyio
async def test_the_runner_keeps_serving_the_admin_page_when_sent_refuses_the_agent(
    tmp_path: Path, make_world: Callable[..., object]
) -> None:
    port = free_port()
    async with voice_server() as sent:
        sent.refuse = HTTPStatus.FORBIDDEN
        settings = Settings(
            _env_file=None,
            database_url=f"sqlite:///{tmp_path}/run.db",
            sent_dm_api_key="k",
            sent_voice_agent_id=AGENT_ID,
            sent_voice_url=sent.url,
            llm_api_key="l",
            port=port,
        )
        main = asyncio.create_task(serve(settings))
        await wait_for_health(port)
        for _ in range(200):
            if sent.handshakes:
                break
            await asyncio.sleep(0.02)
        assert sent.handshakes
        async with httpx.AsyncClient() as client:
            assert (await client.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200
        os.kill(os.getpid(), signal.SIGTERM)
        assert await asyncio.wait_for(main, 20) == 0
