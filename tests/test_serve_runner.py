"""`python -m receptionist` in serve mode: the web app and the /voice/ws route, and no connection to Sent."""

from __future__ import annotations

import asyncio
import os
import signal
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from receptionist.config import Settings
from receptionist.runner import serve

from .conftest import AGENT_ID
from .dialer import SIGNING_SECRET, dial, handshake_headers
from .test_runner import free_port, wait_for_health
from .voice_server import voice_server


@pytest.mark.anyio
async def test_the_runner_in_serve_mode_serves_calls_and_never_connects_out(tmp_path: Path) -> None:
    port = free_port()
    async with voice_server() as sent:
        settings = Settings(
            _env_file=None,
            database_url=f"sqlite:///{tmp_path}/run.db",
            sent_dm_api_key="k",
            sent_voice_agent_id=AGENT_ID,
            sent_voice_url=sent.url,
            sent_voice_signing_secret=SIGNING_SECRET,
            voice_mode="serve",
            llm_api_key="l",
            port=port,
            admin_password="a long enough password",
        )
        main = asyncio.create_task(serve(settings))
        await wait_for_health(port)
        async with dial(port, handshake_headers(event_id="vs_run")) as call:
            await call.ready()
            await call.start_session("vs_run", "call_run", started_at=datetime.now(UTC).isoformat())
            greeting = await call.expect("agent.say")
            assert "Cedar Court Apartments" in greeting["text"]
            async with httpx.AsyncClient() as client:
                await client.post(
                    f"http://127.0.0.1:{port}/api/admin/login", json={"password": "a long enough password"}
                )
                summary = await client.get(f"http://127.0.0.1:{port}/api/admin/summary")
            assert summary.json()["activeCalls"] == 1
            await call.end("vs_run", "caller_hung_up")
            await call.closed_with()
        assert sent.handshakes == []
        os.kill(os.getpid(), signal.SIGTERM)
        assert await asyncio.wait_for(main, 20) == 0


@pytest.mark.anyio
async def test_the_runner_in_serve_mode_without_its_secret_starts_and_refuses_calls(tmp_path: Path) -> None:
    port = free_port()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path}/run.db",
        voice_mode="serve",
        port=port,
        admin_password="a long enough password",
    )
    main = asyncio.create_task(serve(settings))
    await wait_for_health(port)
    async with httpx.AsyncClient() as client:
        await client.post(f"http://127.0.0.1:{port}/api/admin/login", json={"password": "a long enough password"})
        readiness = await client.get(f"http://127.0.0.1:{port}/api/admin/readiness")
    assert readiness.status_code == 200
    assert readiness.json()["agent"]["state"] == "not_running"
    assert "SENT_VOICE_SIGNING_SECRET" in readiness.json()["agent"]["detail"]
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(main, 20) == 0
