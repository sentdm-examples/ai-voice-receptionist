from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from receptionist.cli import main
from receptionist.config import (
    MIN_ADMIN_LENGTH,
    ConfigError,
    Settings,
    build_startup_warnings,
    load_settings,
    normalize_database_url,
)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_the_defaults_describe_an_apartment_community_and_build_a_schedule() -> None:
    config = settings()
    schedule = config.build_schedule()
    assert config.business_name == "Cedar Court Apartments"
    assert config.business_timezone == "America/New_York"
    assert str(schedule.tz) == "America/New_York"
    assert schedule.hours_summary()
    assert config.agent_name == "Cedar Court Apartments receptionist"
    assert config.voice_name == "emma"
    assert config.voice_language == "en-US"


def test_the_environment_overrides_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUSINESS_NAME", "Harbor View Apartments")
    monkeypatch.setenv("DUPLICATE_WINDOW_MINUTES", "30")
    monkeypatch.setenv("FRONT_DESK_NUMBER", "+12125550100")
    config = Settings(_env_file=None)
    assert (config.business_name, config.duplicate_window_minutes, config.front_desk_number) == (
        "Harbor View Apartments",
        30,
        "+12125550100",
    )


def test_empty_environment_values_fall_back_to_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUSINESS_HOURS", "")
    assert Settings(_env_file=None).business_hours.startswith("mon-fri")


def test_an_env_file_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("BUSINESS_NAME=Harbor View Apartments\nMAX_TURNS=12\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    config = Settings()
    assert (config.business_name, config.max_turns) == ("Harbor View Apartments", 12)


@pytest.mark.parametrize(
    ("field", "value", "phrase"),
    [
        ("business_name", "A", "2 to 40 characters"),
        ("business_name", "x" * 41, "2 to 40 characters"),
        ("business_timezone", "Mars/Olympus", "not a time zone name"),
        ("business_hours", "whenever", "not an hours entry"),
        ("closed_dates", "Christmas", "2026-12-25"),
        ("on_call_number", "415 555 0188", "full international number"),
        ("default_country_code", "1", "+1 or +44"),
        ("front_desk_number", "415 555 0100", "full international number"),
        ("front_desk_number", "+1", "full international number"),
        ("greeting", "x" * 301, "300 characters"),
        ("max_turns", 1, "between 2 and 200"),
        ("max_call_seconds", 30, "between 60 and 14400"),
        ("max_concurrent_calls", 0, "between 1 and 100"),
        ("max_utterance_chars", 5, "between 20 and 4096"),
        ("silence_seconds", 0, "between 0.01 and 120"),
        ("filler_seconds", 0.01, "0 to switch it off"),
        ("filler_seconds", 60, "0 to switch it off"),
        ("llm_provider", "gemini", "anthropic, openai"),
        ("llm_base_url", "api.example.com", "http:// or https://"),
        ("llm_timeout_seconds", 0, "between 0.05 and 60"),
        ("llm_max_retries", 9, "between 0 and 5"),
        ("llm_breaker_threshold", 0, "between 1 and 20"),
        ("llm_breaker_cooldown_seconds", -1, "between 0 and 600"),
        ("port", 70000, "between 1 and 65535"),
    ],
)
def test_a_bad_value_is_refused_with_a_plain_message(field: str, value: object, phrase: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(**{field: value})
    message = str(error.value)
    assert message.startswith(field.upper() + ": ")
    assert phrase in message
    assert "Value error" not in message
    assert "pydantic" not in message.lower()


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(business_timezone="Mars/Olympus", duplicate_window_minutes=0, llm_provider="gemini")
    assert str(error.value).count("\n") == 2


def test_the_front_desk_error_suggests_the_full_number() -> None:
    with pytest.raises(ConfigError, match=r"Did you mean \+14155550100\?"):
        load_settings(front_desk_number="415-555-0100")


def test_a_bad_environment_stops_the_cli_with_a_readable_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BUSINESS_TIMEZONE", "Mars/Olympus")
    monkeypatch.setenv("PORT", "seven")
    assert main(["doctor"]) == 2
    err = capsys.readouterr().err
    assert "The settings are not valid" in err
    assert "BUSINESS_TIMEZONE: 'Mars/Olympus' is not a time zone name" in err
    assert "PORT" in err
    assert "Traceback" not in err


def test_a_valid_front_desk_number_is_kept_as_written() -> None:
    assert settings(front_desk_number="+12125550100").front_desk_number == "+12125550100"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgres://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
        ("postgresql://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
        ("postgresql+psycopg://u:p@host/db", "postgresql+psycopg://u:p@host/db"),
        ("sqlite:///x.db", "sqlite:///x.db"),
        ("  sqlite:///x.db  ", "sqlite:///x.db"),
    ],
)
def test_database_urls_are_normalised_for_the_psycopg_driver(url: str, expected: str) -> None:
    assert normalize_database_url(url) == expected


def test_the_database_defaults_to_a_local_sqlite_file_and_follows_database_url() -> None:
    assert settings().resolved_database_url == "sqlite:///./data/receptionist.db"
    assert settings(postgres_url="postgres://h/db").resolved_database_url == "postgresql+psycopg://h/db"
    assert (
        settings(database_url="sqlite:///a.db", postgres_url="postgres://h/db").resolved_database_url
        == "sqlite:///a.db"
    )


@pytest.mark.parametrize(
    ("value", "hops"), [("", 0), ("false", 0), ("0", 0), ("off", 0), ("true", 1), ("yes", 1), ("2", 2), ("weird", 1)]
)
def test_trust_proxy_counts_hops(value: str, hops: int) -> None:
    assert settings(trust_proxy=value).proxy_hops == hops


def test_the_model_name_defaults_per_provider_and_can_be_set() -> None:
    assert settings(llm_provider="anthropic").model_name == "claude-haiku-4-5"
    assert settings(llm_provider="openai").model_name == "gpt-4o-mini"
    assert settings(llm_provider="OpenAI", llm_model="mistral-small").model_name == "mistral-small"


def test_the_template_lists_are_split_on_commas() -> None:
    config = settings(template_work_order=" mine , sent_a ")
    assert config.work_order_candidates() == ["mine", "sent_a"]
    assert settings().work_order_candidates() == ["work_order_confirmation"]
    assert settings().work_order_update_candidates() == ["work_order_update"]
    assert settings().work_order_alert_candidates() == ["work_order_alert"]


def test_the_agent_name_can_be_set() -> None:
    assert settings(sent_voice_agent_name="Front line").agent_name == "Front line"


def test_a_complete_configuration_has_no_warnings() -> None:
    full = settings(
        sent_dm_api_key="k",
        sent_dm_webhook_secret="s",
        llm_api_key="l",
        sent_voice_agent_id="agent_1",
        front_desk_number="+12125550100",
        on_call_number="+12125550101",
        business_name="Harbor View Apartments",
        admin_password="a long enough password",
    )
    assert full.startup_warnings() == []


def test_an_empty_configuration_warns_about_every_missing_piece() -> None:
    text = " ".join(settings().startup_warnings())
    for name in ("SENT_DM_API_KEY", "LLM_API_KEY", "SENT_DM_WEBHOOK_SECRET", "FRONT_DESK_NUMBER", "ADMIN_PASSWORD"):
        assert name in text


def test_the_agent_id_warning_only_appears_when_a_key_exists() -> None:
    assert "SENT_VOICE_AGENT_ID" not in " ".join(settings().startup_warnings())
    assert "SENT_VOICE_AGENT_ID" in " ".join(settings(sent_dm_api_key="k").startup_warnings())


def test_a_short_admin_password_and_sandbox_mode_are_flagged() -> None:
    warnings = build_startup_warnings(
        has_api_key=True,
        has_webhook_secret=True,
        has_llm_key=True,
        has_agent_id=True,
        has_front_desk=True,
        admin_length=MIN_ADMIN_LENGTH - 1,
        sandbox=True,
    )
    assert any("shorter than" in warning for warning in warnings)
    assert any("SENT_SANDBOX" in warning for warning in warnings)


def test_warnings_never_contain_a_secret() -> None:
    config = settings(sent_dm_api_key="sk-real-key", llm_api_key="llm-real-key", admin_password="short")
    text = " ".join(config.startup_warnings())
    assert "sk-real-key" not in text
    assert "llm-real-key" not in text
    assert "short" not in text.replace("shorter", "")


PLATFORM_FIELDS = {
    "sent_base_url",
    "sent_voice_url",
    "postgres_url",
    "postgres_url_non_pooling",
    "vercel",
    "vercel_url",
    "vercel_project_production_url",
    "vercel_branch_url",
}


def example_names() -> set[str]:
    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
    return set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.MULTILINE))


def test_the_env_example_names_every_setting_a_person_chooses() -> None:
    missing = {name for name in Settings.model_fields if name.upper() not in example_names()} - PLATFORM_FIELDS
    assert missing == set()


def test_the_env_example_names_no_setting_that_does_not_exist() -> None:
    known = {name.upper() for name in Settings.model_fields}
    assert example_names() - known == set()
