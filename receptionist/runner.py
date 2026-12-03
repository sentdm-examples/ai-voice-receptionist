"""`python -m receptionist`: the web app and the Sent voice agent in one event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import Protocol

import uvicorn
from sentdm_voice_agents import Refused

from .config import Settings
from .main import create_app
from .state import AppState
from .voice import AgentStatus, ReceptionistAgent, serve_status

log = logging.getLogger("receptionist")

MAX_BACKOFF_SECONDS = 60.0
REFUSED_DELAY_SECONDS = 120.0
HEALTHY_SECONDS = 60.0
AGENT_STOP_SECONDS = 10.0
SERVER_STOP_SECONDS = 15.0

Wait = Callable[[asyncio.Event, float], Awaitable[None]]


class _Server(uvicorn.Server):
    """A server that leaves SIGINT and SIGTERM to the runner, so the voice agent stops with it."""

    def install_signal_handlers(self) -> None:
        return None

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class AgentLike(Protocol):
    async def run(self) -> None: ...

    def stop(self) -> None: ...


def missing_setting(settings: Settings) -> str | None:
    if not settings.sent_dm_api_key:
        return "SENT_DM_API_KEY is not set."
    if not settings.sent_voice_agent_id:
        return "SENT_VOICE_AGENT_ID is not set. Run python -m receptionist.cli agent create."
    if not settings.llm_api_key:
        return "LLM_API_KEY is not set."
    return None


def backoff(attempt: int) -> float:
    return min(MAX_BACKOFF_SECONDS, 2.0 ** min(attempt, 6))


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def supervise(
    make_agent: Callable[[], AgentLike],
    status: AgentStatus,
    stop: asyncio.Event,
    *,
    wait: Wait = _sleep_or_stop,
) -> None:
    """Runs the Sent agent until `stop` is set. The SDK reconnects by itself, so this only restarts a run that ended."""
    attempt = 0
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        agent = make_agent()
        status.set("connecting", "Connecting to Sent.")
        started = loop.time()
        runner = asyncio.ensure_future(agent.run())
        stopper = asyncio.ensure_future(stop.wait())
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        if stop.is_set():
            agent.stop()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await runner
            break
        delay = backoff(attempt)
        try:
            runner.result()
        except Refused as refusal:
            log.error("Sent refused the voice agent connection: %s", refusal)
            status.set("refused", f"Sent refused the connection ({refusal.status}): {refusal.reason}.")
            delay = REFUSED_DELAY_SECONDS
        except Exception as error:
            log.warning("The voice agent stopped: %s: %s", type(error).__name__, error)
            status.set("connecting", f"The connection to Sent ended ({type(error).__name__}). Trying again.")
        else:
            status.set("connecting", "The connection to Sent ended. Trying again.")
        attempt = 0 if loop.time() - started > HEALTHY_SECONDS else attempt + 1
        log.info("Restarting the voice agent in %.0f seconds.", delay)
        await wait(stop, delay)
    status.set("stopped", "The voice agent was stopped.")


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("websockets", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def _serve_web(server: uvicorn.Server) -> int:
    """uvicorn exits the process when it cannot bind its port. A task must not do that, so turn it into a code."""
    try:
        await server.serve()
    except SystemExit as exit_request:
        return exit_request.code if isinstance(exit_request.code, int) else 1
    return 0


async def serve(settings: Settings) -> int:
    status = serve_status(settings) if settings.serving else AgentStatus()
    app = create_app(settings, status=status)
    state: AppState = app.state.services
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        proxy_headers=bool(settings.proxy_hops),
        forwarded_allow_ips="*" if settings.proxy_hops else None,
    )
    server = _Server(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)

    problem = None if settings.serving else missing_setting(settings)
    agent_task: asyncio.Task[None] | None = None
    if settings.serving:
        log.info("VOICE_MODE is serve: Sent dials this app at /voice/ws, so no connection to Sent is opened.")
    elif problem:
        status.set("not_running", f"The voice agent is not running. {problem}")
    else:
        agent_task = asyncio.create_task(
            supervise(
                lambda: ReceptionistAgent(
                    api_key=settings.sent_dm_api_key,
                    agent_id=settings.sent_voice_agent_id,
                    manager=state.manager,
                    status=status,
                    url=settings.sent_voice_url,
                ),
                status,
                stop,
            )
        )

    server_task = asyncio.create_task(_serve_web(server))
    stopper = asyncio.create_task(stop.wait())
    code = 0
    try:
        await asyncio.wait({server_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        server.should_exit = True
        stopper.cancel()
        if agent_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(agent_task, AGENT_STOP_SECONDS)
        try:
            code = await asyncio.wait_for(server_task, SERVER_STOP_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            server_task.cancel()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)
    if code:
        print(
            f"The web server could not start on {settings.host}:{settings.port}. "
            "Another program may be using the port. Set PORT to a free port.",
            file=sys.stderr,
        )
    return code
