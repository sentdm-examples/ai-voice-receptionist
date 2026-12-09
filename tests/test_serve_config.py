"""Mode selection, the serve mode settings and the database URLs that a serverless platform sets."""

from __future__ import annotations

import json
import logging
import tomllib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.testclient import WebSocketDenialResponse

from receptionist import vercel
from receptionist.config import ConfigError, Settings, load_settings, normalize_database_url
from receptionist.db import make_engine
from receptionist.main import create_app
from receptionist.voice import AgentStatus

from .conftest import make_settings
from .dialer import SIGNING_SECRET

POSTGRES = "postgresql://user:pass@db.example.com:5432/app?sslmode=require"
PASSWORD = "a long enough password"


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **{"admin_password": PASSWORD, **values})


def test_connect_is_the_default_mode() -> None:
    config = settings()
    assert config.voice_mode == "connect"
    assert not config.serving
    assert config.serve_problems() == []


def test_the_mode_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("VOICE_MODE", " Serve ")
    assert load_settings().serving


def test_an_unknown_mode_is_refused_with_a_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICE_MODE", "dial")
    with pytest.raises(ConfigError) as refusal:
        load_settings()
    assert "VOICE_MODE" in str(refusal.value)
    assert "connect" in str(refusal.value)
    assert "serve" in str(refusal.value)


def test_serve_mode_needs_the_agent_id_and_the_signing_secret() -> None:
    problems = settings(voice_mode="serve").serve_problems()
    assert len(problems) == 2
    assert "SENT_VOICE_AGENT_ID" in problems[0]
    assert "agent create --websocket-url" in problems[0]
    assert "SENT_VOICE_SIGNING_SECRET" in problems[1]
    assert "agent rotate-secret" in problems[1]
    assert settings(voice_mode="serve", sent_voice_agent_id="agent_1").serve_problems() == [problems[1]]
    ready = settings(voice_mode="serve", sent_voice_agent_id="agent_1", sent_voice_signing_secret=SIGNING_SECRET)
    assert ready.serve_problems() == []


def test_the_startup_warnings_name_what_serve_mode_lacks_once() -> None:
    warnings = settings(voice_mode="serve", sent_dm_api_key="key").startup_warnings()
    assert sum("SENT_VOICE_AGENT_ID" in warning for warning in warnings) == 1
    assert sum("SENT_VOICE_SIGNING_SECRET" in warning for warning in warnings) == 1
    assert not any("SENT_VOICE_SIGNING_SECRET" in warning for warning in settings().startup_warnings())


@pytest.mark.parametrize("secret", [SIGNING_SECRET, SIGNING_SECRET.removeprefix("whsec_")])
def test_the_signing_secret_is_accepted_with_or_without_its_prefix(secret: str) -> None:
    assert settings(sent_voice_signing_secret=f"  {secret}  ").sent_voice_signing_secret == secret


@pytest.mark.parametrize("secret", ["not base64 at all!", "whsec_", "whsec_***"])
def test_a_signing_secret_that_cannot_be_decoded_is_refused_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("SENT_VOICE_SIGNING_SECRET", secret)
    with pytest.raises(ConfigError) as refusal:
        load_settings()
    assert "SENT_VOICE_SIGNING_SECRET" in str(refusal.value)
    assert "whsec_" in str(refusal.value)
    assert secret.strip() not in str(refusal.value).replace("whsec_ value", "")


def test_the_call_limit_of_a_dialled_agent_stays_under_a_hobby_function() -> None:
    assert settings().call_limit_seconds == 600
    serving = settings(voice_mode="serve")
    assert serving.call_limit_seconds == 270
    assert serving.conversation_limit_seconds == 250
    assert settings().conversation_limit_seconds == 600


def test_a_call_limit_that_was_set_is_kept_in_serve_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("VOICE_MODE", "serve")
    monkeypatch.setenv("MAX_CALL_SECONDS", "780")
    config = load_settings()
    assert (config.call_limit_seconds, config.conversation_limit_seconds) == (780, 760)
    assert not any("MAX_CALL_SECONDS" in warning for warning in config.startup_warnings())


def test_a_call_limit_beyond_any_function_plan_is_warned_about() -> None:
    warnings = settings(voice_mode="serve", max_call_seconds=900).startup_warnings()
    assert any("MAX_CALL_SECONDS is 900" in warning and "300 seconds on Hobby" in warning for warning in warnings)
    assert not any("MAX_CALL_SECONDS" in warning for warning in settings(max_call_seconds=900).startup_warnings())


def test_the_manager_ends_a_call_before_the_limit_of_the_agent() -> None:
    config = make_settings("sqlite:///:memory:", voice_mode="serve", sent_voice_signing_secret=SIGNING_SECRET)
    assert config.call_limit_seconds == 270
    assert config.conversation_limit_seconds == 250


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgres://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
        ("postgresql://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
        ("postgresql://u:p@h/db?sslmode=require", "postgresql+psycopg://u:p@h/db?sslmode=require"),
        (
            "postgres://u:p@h/db?sslmode=require&channel_binding=require",
            "postgresql+psycopg://u:p@h/db?sslmode=require&channel_binding=require",
        ),
        ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("  postgres://u:p@h/db  ", "postgresql+psycopg://u:p@h/db"),
        ("sqlite:///./x.db", "sqlite:///./x.db"),
    ],
)
def test_database_urls_are_normalized_for_psycopg(url: str, expected: str) -> None:
    assert normalize_database_url(url) == expected


def test_the_database_comes_from_the_first_variable_that_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings().resolved_database_url == "sqlite:///./data/receptionist.db"
    assert settings(postgres_url_non_pooling="postgres://a@h/db").resolved_database_url.endswith("a@h/db")
    both = settings(postgres_url_non_pooling="postgres://a@h/unpooled", postgres_url="postgres://a@h/pooled")
    assert both.resolved_database_url.endswith("/pooled")
    every = settings(database_url="postgres://a@h/primary", postgres_url="postgres://a@h/pooled")
    assert every.resolved_database_url.endswith("/primary")
    monkeypatch.setenv("POSTGRES_URL_NON_POOLING", "postgres://a@h/env")
    assert load_settings().resolved_database_url == "postgresql+psycopg://a@h/env"


def test_vercel_without_postgres_is_refused_with_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(ConfigError) as refusal:
        load_settings()
    assert "DATABASE_URL" in str(refusal.value)
    assert "Postgres" in str(refusal.value)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/x.db")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.setenv("POSTGRES_URL", POSTGRES)
    assert load_settings().resolved_database_url.startswith("postgresql+psycopg://")


def test_the_known_hosts_come_from_the_public_address_and_the_vercel_variables() -> None:
    assert settings().known_hosts == []
    config = settings(
        public_base_url="https://Calls.Example.com/",
        vercel_project_production_url="harbor.vercel.app",
        vercel_url="harbor-abc123.vercel.app",
        vercel_branch_url="harbor-git-main.vercel.app",
    )
    assert config.public_base_url == "https://Calls.Example.com"
    assert config.known_hosts == [
        "calls.example.com",
        "harbor.vercel.app",
        "harbor-abc123.vercel.app",
        "harbor-git-main.vercel.app",
    ]


@pytest.mark.parametrize("address", ["calls.example.com", "ftp://calls.example.com", "https://calls.example.com/app"])
def test_a_public_address_must_be_an_origin(address: str) -> None:
    with pytest.raises(ValidationError, match="public address"):
        settings(public_base_url=address)


def test_a_serverless_pool_is_small_and_a_server_pool_is_not() -> None:
    small = make_engine(POSTGRES.replace("postgresql://", "postgresql+psycopg://"), serverless=True)
    large = make_engine(POSTGRES.replace("postgresql://", "postgresql+psycopg://"))
    assert (small.pool.size(), small.pool._max_overflow) == (2, 3)  # type: ignore[attr-defined]
    assert large.pool.size() > small.pool.size()  # type: ignore[attr-defined]
    small.dispose()
    large.dispose()


def test_force_serve_mode_only_acts_on_vercel_and_never_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    vercel.force_serve_mode()
    assert "VOICE_MODE" not in os.environ
    monkeypatch.setenv("VERCEL", "1")
    vercel.force_serve_mode()
    assert os.environ["VOICE_MODE"] == "serve"
    monkeypatch.setenv("VOICE_MODE", "connect")
    vercel.force_serve_mode()
    assert os.environ["VOICE_MODE"] == "connect"


def test_the_vercel_entry_serves_in_serve_mode_without_opening_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("POSTGRES_URL", POSTGRES)
    monkeypatch.setenv("SENT_VOICE_AGENT_ID", "agent_1")
    monkeypatch.setenv("SENT_VOICE_SIGNING_SECRET", SIGNING_SECRET)
    app = vercel.build_app()
    state = app.state.services
    try:
        assert state.settings.serving
        assert state.status.state == "serving"
        with pytest.raises(WebSocketDenialResponse) as refusal, TestClient(app).websocket_connect("/voice/ws"):
            pass
        assert refusal.value.status_code == 401
        assert not state.db._ready
    finally:
        state.db.dispose()


def test_the_vercel_entry_explains_a_bad_setting_instead_of_failing_to_import(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./x.db")
    with caplog.at_level(logging.ERROR, logger="receptionist"):
        app = vercel.build_app()
    client = TestClient(app)
    for path in ("/", "/healthz", "/api/admin/summary"):
        response = client.get(path)
        assert response.status_code == 503
        assert "DATABASE_URL" in response.json()["error"]
        assert response.json()["code"] == "not_configured"


def test_the_vercel_entry_does_not_leak_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(vercel, "create_app", explode)
    with caplog.at_level(logging.ERROR, logger="receptionist"):
        response = TestClient(vercel.build_app()).get("/")
    assert response.status_code == 503
    assert "hunter2" not in response.text
    assert "function logs" in response.json()["error"]


def test_an_app_in_serve_mode_serves_the_admin_files_and_the_service_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = settings(
        voice_mode="serve",
        database_url="sqlite:///:memory:",
        sent_voice_agent_id="agent_1",
        sent_voice_signing_secret=SIGNING_SECRET,
    )
    app = create_app(config, status=AgentStatus())
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert "javascript" in client.get("/sw.js").headers["content-type"]
        assert client.get("/static/js/dashboard.js").status_code == 200
        assert client.get("/static/css/app.css").status_code == 200


ROOT = Path(__file__).resolve().parent.parent


def test_the_vercel_files_point_at_the_entry_point_and_the_data_files_that_exist() -> None:
    config = json.loads((ROOT / "vercel.json").read_text())
    function = config["functions"]["app.py"]
    assert (ROOT / "app.py").is_file()
    assert "build_app" in (ROOT / "app.py").read_text()
    assert function["maxDuration"] == "max"
    includes = function["includeFiles"].strip("{}").split(",")
    assert includes == [
        "receptionist/static/**",
        "receptionist/templates/*.json",
        "receptionist/prompt.txt",
    ]
    for pattern in includes:
        assert list(ROOT.glob(pattern)), pattern
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["tool"]["vercel"]["entrypoint"] == "app:app"
    dependencies = " ".join(project["project"]["dependencies"])
    assert "uvicorn[standard]" in dependencies
    assert "psycopg[binary]" in dependencies


def test_the_vercel_ignore_file_keeps_secrets_and_tests_out_of_the_upload() -> None:
    ignored = (ROOT / ".vercelignore").read_text().split()
    for name in (".env", ".env.*", "tests", ".venv", "data"):
        assert name in ignored
