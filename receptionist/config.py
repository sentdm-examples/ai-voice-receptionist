from __future__ import annotations

import base64
import binascii
import re
from datetime import date
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .phone import is_e164, normalize_phone
from .schedule import (
    DAY_NAMES,
    Schedule,
    TriageRule,
    Windows,
    parse_dates,
    parse_hours,
    parse_on_call_schedule,
    parse_triage_rules,
)

DEFAULT_DATABASE_URL = "sqlite:///./data/receptionist.db"
MIN_ADMIN_LENGTH = 10
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_MAX_TICKETS_PER_NUMBER_PER_HOUR = 5
DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR = 5
MIN_CALL_SECONDS = 60
LLM_PROVIDERS = ("anthropic", "openai")
DEFAULT_MODELS = {"anthropic": "claude-haiku-4-5", "openai": "gpt-4o-mini"}
DEFAULT_BUSINESS_NAME = "Cedar Court Apartments"
DEFAULT_MAINTENANCE_RULES = (
    "Gas smell or carbon monoxide alarm:emergency:transfer; "
    "Fire, smoke or sparking:emergency:transfer; "
    "Active flooding:emergency:transfer; "
    "No heat:urgent:alert; "
    "Lockout:urgent:alert; "
    "Appliance or fixture:routine:next_day; "
    "Clogged sink or toilet:routine:next_day; "
    "Pests:routine:next_day"
)
TEMPLATE_FILES = ("work_order_confirmation", "work_order_update", "work_order_alert")
AI_DISCLOSURE = re.compile(r"\b(ai|artificial|automated|virtual)\b", re.IGNORECASE)
COUNTRY_CODE = re.compile(r"^\+[1-9]\d{0,2}$")
VOICE_MODES = ("connect", "serve")
SERVE_CALL_SECONDS = 270
SERVE_WRAP_UP_SECONDS = 20
LONGEST_FUNCTION_SECONDS = 800


def _full_number(value: str, name: str) -> str:
    value = value.strip()
    if value and not is_e164(value):
        normalized = normalize_phone(value, "+1")
        raise ValueError(
            f"The {name} must be a full international number such as +12125550100."
            + (f" Did you mean {normalized}?" if normalized else "")
        )
    return value


class ConfigError(Exception):
    """The environment holds a value the app cannot use. The message names each variable and what to change."""


def normalize_database_url(url: str) -> str:
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def split_names(value: str) -> list[str]:
    return [name.strip() for name in value.split(",") if name.strip()]


def build_startup_warnings(
    *,
    has_api_key: bool,
    has_webhook_secret: bool,
    has_llm_key: bool,
    has_agent_id: bool,
    has_front_desk: bool,
    admin_length: int,
    sandbox: bool,
) -> list[str]:
    warnings: list[str] = []
    if not has_api_key:
        warnings.append("SENT_DM_API_KEY is not set. The agent cannot connect to Sent and no text can be sent.")
    if has_api_key and not has_agent_id:
        warnings.append(
            "SENT_VOICE_AGENT_ID is not set. Run python -m receptionist.cli agent create to make the voice agent."
        )
    if not has_llm_key:
        warnings.append("LLM_API_KEY is not set. Calls cannot be answered without a language model key.")
    if not has_webhook_secret:
        warnings.append("SENT_DM_WEBHOOK_SECRET is not set. The call log and text status stay empty until it is.")
    if not has_front_desk:
        warnings.append("FRONT_DESK_NUMBER is not set. A call the assistant cannot handle ends with a goodbye.")
    if admin_length == 0:
        warnings.append("ADMIN_PASSWORD is not set. Anyone who can open this page can read call transcripts.")
    elif admin_length < MIN_ADMIN_LENGTH:
        warnings.append(f"ADMIN_PASSWORD is shorter than {MIN_ADMIN_LENGTH} characters. Use a longer one.")
    if sandbox:
        warnings.append("SENT_SANDBOX is true. Texts are validated by Sent but never delivered.")
    return warnings


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    sent_dm_api_key: str = ""
    sent_dm_webhook_secret: str = ""
    sent_sandbox: bool = False
    sent_base_url: str = ""
    sent_voice_url: str = ""
    sent_voice_agent_id: str = ""
    sent_voice_agent_name: str = ""
    sent_voice_signing_secret: str = ""
    voice_mode: Literal["connect", "serve"] = "connect"
    voice_name: str = "emma"
    voice_language: str = "en-US"
    public_base_url: str = ""

    business_name: str = DEFAULT_BUSINESS_NAME
    business_timezone: str = "America/New_York"
    business_hours: str = "mon-fri 09:00-17:00; sat 09:00-13:00"
    closed_dates: str = ""
    default_country_code: str = "+1"
    front_desk_number: str = ""
    on_call_number: str = ""
    on_call_schedule: str = ""
    browser_call_text_number: str = ""
    maintenance_rules: str = DEFAULT_MAINTENANCE_RULES
    duplicate_window_minutes: int = 120
    max_tickets_per_number_per_hour: int = DEFAULT_MAX_TICKETS_PER_NUMBER_PER_HOUR
    max_messages_per_number_per_hour: int = DEFAULT_MAX_MESSAGES_PER_NUMBER_PER_HOUR
    greeting: str = ""

    max_turns: int = 40
    max_call_seconds: int = 600
    max_concurrent_calls: int = 5
    max_utterance_chars: int = 500
    call_retention_days: int = 0
    silence_seconds: float = 20.0
    filler_seconds: float = 4.0

    llm_provider: str = "anthropic"
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_timeout_seconds: float = 12.0
    llm_max_retries: int = 2
    llm_breaker_threshold: int = 3
    llm_breaker_cooldown_seconds: float = 30.0

    admin_password: str = ""
    trust_proxy: str = ""

    database_url: str = ""
    postgres_url: str = ""
    postgres_url_non_pooling: str = ""
    vercel: str = ""
    vercel_url: str = ""
    vercel_project_production_url: str = ""
    vercel_branch_url: str = ""
    host: str = "127.0.0.1"
    port: int = 8000

    template_work_order: str = "work_order_confirmation"
    template_work_order_update: str = "work_order_update"
    template_work_order_alert: str = "work_order_alert"

    @field_validator("voice_mode", mode="before")
    @classmethod
    def _mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip().lower()
            if value not in VOICE_MODES:
                raise ValueError(
                    "VOICE_MODE must be connect, where this app connects out to Sent, "
                    "or serve, where Sent connects in to this app."
                )
        return value

    @field_validator("sent_voice_signing_secret")
    @classmethod
    def _signing_secret(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        try:
            key = base64.b64decode(value.removeprefix("whsec_"), validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if not key:
            raise ValueError(
                "The signing secret must be the whsec_ value that Sent showed once when the agent was created."
            )
        return value

    @field_validator("public_base_url")
    @classmethod
    def _public_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return value
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query:
            raise ValueError("The public address must look like https://your-app.example.com, with no path.")
        return value

    @field_validator("business_name")
    @classmethod
    def _business_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if not 2 <= len(value) <= 40:
            raise ValueError("The business name must be 2 to 40 characters, because it goes into the text message.")
        return value

    @field_validator("business_timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"'{value}' is not a time zone name. Use a name such as America/New_York.") from None
        return value

    @field_validator("business_hours")
    @classmethod
    def _hours(cls, value: str) -> str:
        parse_hours(value)
        return value

    @field_validator("closed_dates")
    @classmethod
    def _closed(cls, value: str) -> str:
        parse_dates(value)
        return value

    @field_validator("call_retention_days")
    @classmethod
    def _retention(cls, value: int) -> int:
        if not 0 <= value <= 3650:
            raise ValueError("The call retention must be between 0 (keep calls) and 3650 days.")
        return value

    @field_validator("default_country_code")
    @classmethod
    def _country(cls, value: str) -> str:
        value = value.strip()
        if not COUNTRY_CODE.match(value):
            raise ValueError("The default country code must look like +1 or +44.")
        return value

    @field_validator("front_desk_number")
    @classmethod
    def _front_desk(cls, value: str) -> str:
        return _full_number(value, "front desk number")

    @field_validator("on_call_number")
    @classmethod
    def _on_call(cls, value: str) -> str:
        return _full_number(value, "on-call number")

    @field_validator("on_call_schedule")
    @classmethod
    def _on_call_schedule(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        parse_on_call_schedule(value, lambda number, entry: _full_number(number, "on-call number"))
        return value

    @field_validator("browser_call_text_number")
    @classmethod
    def _browser_call_text(cls, value: str) -> str:
        return _full_number(value, "browser call text number")

    @field_validator("maintenance_rules")
    @classmethod
    def _rules(cls, value: str) -> str:
        parse_triage_rules(value)
        return value

    @field_validator("duplicate_window_minutes")
    @classmethod
    def _duplicate_window(cls, value: int) -> int:
        if not 1 <= value <= 10080:
            raise ValueError("The duplicate window must be between 1 minute and 10080 minutes, which is a week.")
        return value

    @field_validator("max_tickets_per_number_per_hour")
    @classmethod
    def _ticket_cap(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("The ticket limit for one number must be between 1 and 100 per hour.")
        return value

    @field_validator("max_messages_per_number_per_hour")
    @classmethod
    def _message_cap(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("The message limit for one number must be between 1 and 100 per hour.")
        return value

    @field_validator("greeting")
    @classmethod
    def _greeting(cls, value: str) -> str:
        if len(value) > 300:
            raise ValueError("The greeting must be 300 characters or fewer.")
        return value.strip()

    @field_validator("max_turns")
    @classmethod
    def _turns(cls, value: int) -> int:
        if not 2 <= value <= 200:
            raise ValueError("The turn limit must be between 2 and 200.")
        return value

    @field_validator("max_call_seconds")
    @classmethod
    def _seconds(cls, value: int) -> int:
        if not MIN_CALL_SECONDS <= value <= 14400:
            raise ValueError("The call length limit must be between 60 and 14400 seconds, which is what Sent accepts.")
        return value

    @field_validator("max_concurrent_calls")
    @classmethod
    def _concurrent(cls, value: int) -> int:
        if not 1 <= value <= 100:
            raise ValueError("The concurrent call limit must be between 1 and 100.")
        return value

    @field_validator("max_utterance_chars")
    @classmethod
    def _utterance(cls, value: int) -> int:
        if not 20 <= value <= 4096:
            raise ValueError("The utterance limit must be between 20 and 4096 characters.")
        return value

    @field_validator("silence_seconds")
    @classmethod
    def _silence(cls, value: float) -> float:
        if not 0.01 <= value <= 120:
            raise ValueError("The silence timeout must be between 0.01 and 120 seconds.")
        return value

    @field_validator("filler_seconds")
    @classmethod
    def _filler(cls, value: float) -> float:
        if value != 0 and not 0.05 <= value <= 30:
            raise ValueError("The filler delay must be 0 to switch it off, or between 0.05 and 30 seconds.")
        return value

    @field_validator("llm_provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in LLM_PROVIDERS:
            raise ValueError(f"The provider must be one of {', '.join(LLM_PROVIDERS)}.")
        return value

    @field_validator("llm_base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and not re.match(r"^https?://[^\s/]+", value):
            raise ValueError("The base URL must start with http:// or https://.")
        return value

    @field_validator("llm_timeout_seconds")
    @classmethod
    def _llm_timeout(cls, value: float) -> float:
        if not 0.05 <= value <= 60:
            raise ValueError("The language model timeout must be between 0.05 and 60 seconds.")
        return value

    @field_validator("llm_max_retries")
    @classmethod
    def _retries(cls, value: int) -> int:
        if not 0 <= value <= 5:
            raise ValueError("The retry count must be between 0 and 5.")
        return value

    @field_validator("llm_breaker_threshold")
    @classmethod
    def _breaker_threshold(cls, value: int) -> int:
        if not 1 <= value <= 20:
            raise ValueError("The language model breaker threshold must be between 1 and 20 failures.")
        return value

    @field_validator("llm_breaker_cooldown_seconds")
    @classmethod
    def _breaker_cooldown(cls, value: float) -> float:
        if not 0 <= value <= 600:
            raise ValueError("The language model breaker cooldown must be between 0 and 600 seconds.")
        return value

    @field_validator("port")
    @classmethod
    def _port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("The port must be between 1 and 65535.")
        return value

    @property
    def agent_name(self) -> str:
        return self.sent_voice_agent_name.strip() or f"{self.business_name} receptionist"

    @property
    def model_name(self) -> str:
        return self.llm_model.strip() or DEFAULT_MODELS[self.llm_provider]

    @property
    def resolved_database_url(self) -> str:
        chosen = self.database_url or self.postgres_url or self.postgres_url_non_pooling or DEFAULT_DATABASE_URL
        return normalize_database_url(chosen)

    @property
    def database_is_file(self) -> bool:
        return self.resolved_database_url.startswith("sqlite")

    @property
    def serving(self) -> bool:
        """Sent dials this app, so the app holds no connection of its own."""
        return self.voice_mode == "serve"

    def call_seconds_for(self, serving: bool) -> int:
        """The longest call for an agent that Sent dials (`serving`) or one that connects out. A Vercel function
        stops after 300 seconds on Hobby, so the default for a dialled agent leaves room under that."""
        if serving and "max_call_seconds" not in self.model_fields_set:
            return SERVE_CALL_SECONDS
        return self.max_call_seconds

    @property
    def call_limit_seconds(self) -> int:
        return self.call_seconds_for(self.serving)

    @property
    def conversation_limit_seconds(self) -> int:
        """When the assistant starts to end a call itself. In serve mode it is earlier than the limit of the agent."""
        if not self.serving:
            return self.call_limit_seconds
        return max(MIN_CALL_SECONDS, self.call_limit_seconds - SERVE_WRAP_UP_SECONDS)

    @property
    def known_hosts(self) -> list[str]:
        """The host names this app is known by, from PUBLIC_BASE_URL and the Vercel variables."""
        hosts: list[str] = []
        if self.public_base_url:
            hosts.append((urlsplit(self.public_base_url).hostname or "").lower())
        for name in (self.vercel_project_production_url, self.vercel_url, self.vercel_branch_url):
            host = name.strip().lower().removeprefix("https://").split("/")[0]
            if host:
                hosts.append(host)
        return list(dict.fromkeys(host for host in hosts if host))

    def serve_problems(self) -> list[str]:
        """What stops this app from taking a call that Sent dials. Empty in connect mode."""
        if not self.serving:
            return []
        problems: list[str] = []
        if not self.sent_voice_agent_id:
            problems.append(
                "SENT_VOICE_AGENT_ID is not set, so this app cannot tell that a call is meant for it. "
                "Run python -m receptionist.cli agent create --websocket-url wss://YOUR-HOST/voice/ws."
            )
        if not self.sent_voice_signing_secret:
            problems.append(
                "SENT_VOICE_SIGNING_SECRET is not set, so this app refuses every connection from Sent. "
                "The agent create command prints it once. Run python -m receptionist.cli agent rotate-secret "
                "to get a new one."
            )
        return problems

    @model_validator(mode="after")
    def _serverless(self) -> Settings:
        if self.vercel and self.database_is_file:
            raise ValueError(
                "DATABASE_URL is not set. Vercel keeps no files between calls, so add Postgres to the project "
                "(Storage tab, or Neon) and redeploy. The project then gets DATABASE_URL or POSTGRES_URL."
            )
        return self

    @property
    def loopback_only(self) -> bool:
        """True when this app listens on the local machine only: not on Vercel, not in serve mode, and bound to a
        loopback host."""
        return not self.vercel and not self.serving and self.host.strip().lower() in LOOPBACK_HOSTS

    @model_validator(mode="after")
    def _admin_password(self) -> Settings:
        if len(self.admin_password) < MIN_ADMIN_LENGTH and not self.loopback_only:
            raise ValueError(
                f"ADMIN_PASSWORD must be at least {MIN_ADMIN_LENGTH} characters. Without it anyone who can reach "
                "this app could read call transcripts and phone numbers. An empty or short password is accepted "
                "only for a local run on 127.0.0.1, ::1 or localhost, outside Vercel and serve mode."
            )
        return self

    @property
    def proxy_hops(self) -> int:
        """How many proxies stand in front of this app. Empty means none, except on Vercel, which always has one.
        An explicit TRUST_PROXY wins, so TRUST_PROXY=0 switches it off."""
        value = self.trust_proxy.strip().lower()
        if not value:
            return 1 if self.vercel else 0
        if value in {"false", "0", "no", "off"}:
            return 0
        if value in {"true", "yes", "on"}:
            return 1
        return int(value) if value.isdigit() else 1

    @property
    def opening_windows(self) -> Windows:
        return parse_hours(self.business_hours)

    @property
    def closed_day_set(self) -> frozenset[date]:
        return parse_dates(self.closed_dates)

    @property
    def parsed_on_call(self) -> dict[int, str]:
        return parse_on_call_schedule(self.on_call_schedule)

    def uncovered_on_call_days(self) -> list[str]:
        """Weekday names, in week order, that have no scheduled on-call number."""
        if self.on_call_number:
            return []
        if not self.on_call_schedule:
            return []
        scheduled = set(self.parsed_on_call.keys())
        return [DAY_NAMES[i] for i in range(7) if i not in scheduled]

    @property
    def on_call_numbers(self) -> list[str]:
        return list(dict.fromkeys(self.parsed_on_call.values()))

    def build_schedule(self) -> Schedule:
        return Schedule(
            timezone=self.business_timezone,
            windows=self.opening_windows,
            closed_dates=self.closed_day_set,
            on_call=self.parsed_on_call,
        )

    def work_order_candidates(self) -> list[str]:
        return split_names(self.template_work_order)

    def work_order_update_candidates(self) -> list[str]:
        return split_names(self.template_work_order_update)

    def work_order_alert_candidates(self) -> list[str]:
        return split_names(self.template_work_order_alert)

    @property
    def triage_rules(self) -> tuple[TriageRule, ...]:
        return parse_triage_rules(self.maintenance_rules)

    def greeting_text(self) -> str:
        if self.greeting:
            return self.greeting
        return (
            f"Thank you for calling {self.business_name}. I am an AI assistant for maintenance requests. "
            "If anyone is in danger, hang up and call 911. What is the problem?"
        )

    def startup_warnings(self) -> list[str]:
        warnings = build_startup_warnings(
            has_api_key=bool(self.sent_dm_api_key),
            has_webhook_secret=bool(self.sent_dm_webhook_secret),
            has_llm_key=bool(self.llm_api_key),
            has_agent_id=bool(self.sent_voice_agent_id) or self.serving,
            has_front_desk=bool(self.front_desk_number),
            admin_length=len(self.admin_password),
            sandbox=self.sent_sandbox,
        )
        warnings.extend(self.serve_problems())
        if self.vercel and not self.serving:
            warnings.append(
                "VOICE_MODE is connect, but this app runs on Vercel, where nothing can hold a connection to Sent. "
                "Set VOICE_MODE=serve."
            )
        if self.serving and self.call_limit_seconds > LONGEST_FUNCTION_SECONDS - 20:
            warnings.append(
                f"MAX_CALL_SECONDS is {self.call_limit_seconds}. A Vercel function stops after 300 seconds on "
                f"Hobby and {LONGEST_FUNCTION_SECONDS} on Pro, so a call that long would be cut off."
            )
        warnings.extend(self.line_warnings())
        return warnings

    def line_warnings(self) -> list[str]:
        """What is missing for the maintenance line to work as a tenant expects."""
        warnings: list[str] = []
        if not self.on_call_number and not self.on_call_schedule:
            warnings.append(
                "ON_CALL_NUMBER is not set. An emergency cannot be put through to a person. "
                "The ticket is still logged and flagged for the office."
            )

        if self.on_call_schedule and not self.on_call_number:
            uncovered = self.uncovered_on_call_days()
            if uncovered:
                days_text = uncovered[0] if len(uncovered) == 1 else ", ".join(uncovered[:-1]) + f" and {uncovered[-1]}"
                warnings.append(
                    f"ON_CALL_SCHEDULE has no number for {days_text}, and ON_CALL_NUMBER is not set. "
                    "An emergency on those days is not put through to a person. "
                    "The ticket is still logged and flagged for the office."
                )

        if self.business_name == DEFAULT_BUSINESS_NAME:
            warnings.append(
                f"BUSINESS_NAME is still {DEFAULT_BUSINESS_NAME}, the sample name. "
                "Set it to the property company, because tenants hear it."
            )
        if self.greeting and not AI_DISCLOSURE.search(self.greeting):
            warnings.append("GREETING does not say that the caller is talking to an AI. Add that to the greeting.")
        return warnings


def explain_validation(error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        message = str(item["msg"]).removeprefix("Value error, ")
        lines.append(f"{str(item['loc'][0]).upper()}: {message}" if item["loc"] else message)
    return "\n".join(lines)


def load_settings(**overrides: Any) -> Settings:
    try:
        return Settings(**overrides)
    except ValidationError as error:
        raise ConfigError(explain_validation(error)) from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()
