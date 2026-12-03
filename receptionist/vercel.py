"""The app as Vercel runs it: serve mode, where Sent dials `/voice/ws` for each call.

Vercel loads `app` from the root `app.py`, which calls `build_app()`. When the settings are wrong, the app still
starts and answers every request with a message that names what to fix, because a function that fails to import
only shows a bare 500.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import ConfigError, load_settings
from .main import create_app

log = logging.getLogger("receptionist")


def force_serve_mode() -> None:
    """On Vercel nothing can hold a connection to Sent, so serve is the mode unless VOICE_MODE says otherwise."""
    if os.environ.get("VERCEL") and not os.environ.get("VOICE_MODE"):
        os.environ["VOICE_MODE"] = "serve"


def broken_app(message: str) -> FastAPI:
    """An app that only reports why the real one could not start."""
    app = FastAPI(title="AI voice receptionist", docs_url=None, redoc_url=None, openapi_url=None)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    def report(path: str) -> JSONResponse:
        return JSONResponse({"error": message, "code": "not_configured"}, status_code=503)

    return app


def build_app() -> FastAPI:
    force_serve_mode()
    try:
        return create_app(load_settings())
    except ConfigError as error:
        log.error("The settings are not valid:\n%s", error)
        return broken_app(f"The settings are not valid. {error}")
    except Exception:
        log.exception("The app could not start.")
        return broken_app("The app could not start. Read the function logs for the reason.")
