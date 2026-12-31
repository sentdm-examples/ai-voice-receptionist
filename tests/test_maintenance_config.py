"""Settings of the tenant line: the rules, the on-call number, the warnings and the agent record."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from receptionist import cli
from receptionist.config import (
    AI_DISCLOSURE,
    DEFAULT_MAINTENANCE_RULES,
    TEMPLATE_FILES,
    ConfigError,
    Settings,
    load_settings,
)
from receptionist.phone import mask_phone
from receptionist.readiness import OK, WARN, check_agent, check_on_call
from receptionist.schedule import TriageRule
from receptionist.sentclient import AgentInfo, AgentSpec, agent_body

from .conftest import AGENT_ID, FRONT_DESK, ON_CALL, Env, FakeClock, World, say


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def tenant(**overrides: Any) -> Settings:
    return settings(business_name="Harbor View Apartments", **overrides)


def test_the_defaults_of_the_new_settings() -> None:
    config = settings()
    assert config.on_call_number == ""
    assert config.maintenance_rules == DEFAULT_MAINTENANCE_RULES
    assert config.duplicate_window_minutes == 120
    assert config.template_work_order == "work_order_confirmation"
    assert config.template_work_order_update == "work_order_update"
    assert config.template_work_order_alert == "work_order_alert"


def test_the_triage_rules_are_parsed_from_the_setting() -> None:
    rules = tenant(maintenance_rules="Roof leak:emergency:transfer; Pests:routine:next_day").triage_rules
    assert rules == (TriageRule("Roof leak", "emergency", "transfer"), TriageRule("Pests", "routine", "next_day"))


def test_the_default_rules_have_the_three_emergencies() -> None:
    emergencies = [rule.category for rule in tenant().triage_rules if rule.urgency == "emergency"]
    assert emergencies == ["Gas smell or carbon monoxide alarm", "Fire, smoke or sparking", "Active flooding"]


@pytest.mark.parametrize(
    ("value", "phrase"),
    [
        ("Pests:routine", "is not a triage rule"),
        ("Pests:soon:next_day", "is not an urgency"),
        ("Pests:routine:page", "is not an action"),
        ("Gas:emergency:alert", "has to use the action transfer"),
        ("Pests:routine:next_day; Pests:urgent:alert", "listed twice"),
        ("", "No triage rules are set"),
    ],
)
def test_bad_rules_stop_the_app_at_startup_with_the_entry_named(value: str, phrase: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(maintenance_rules=value) if value else load_settings(maintenance_rules=" ")
    message = str(error.value)
    assert message.startswith("MAINTENANCE_RULES: ")
    assert phrase in message


def test_a_bad_rule_is_refused() -> None:
    with pytest.raises(ConfigError, match="MAINTENANCE_RULES"):
        load_settings(maintenance_rules="nonsense")


def test_a_valid_on_call_number_is_kept_as_written() -> None:
    assert settings(on_call_number="+12125550100").on_call_number == "+12125550100"


def test_a_blank_on_call_number_means_none() -> None:
    assert settings(on_call_number="  ").on_call_number == ""


@pytest.mark.parametrize("number", ["212-555-0100", "12125550100", "+1212555", "not a number", "+0123456789"])
def test_an_on_call_number_has_to_be_a_full_international_number(number: str) -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(on_call_number=number)
    message = str(error.value)
    assert message.startswith("ON_CALL_NUMBER: The on-call number must be a full international number")
    assert "+12125550100" in message


def test_the_on_call_error_suggests_the_full_number() -> None:
    with pytest.raises(ConfigError, match=r"Did you mean \+14155550100\?"):
        load_settings(on_call_number="415-555-0100")


def test_the_front_desk_error_still_names_the_front_desk() -> None:
    with pytest.raises(ConfigError, match="The front desk number must be a full international number"):
        load_settings(front_desk_number="415")


@pytest.mark.parametrize("minutes", [0, -5, 10081, 100000])
def test_the_duplicate_window_has_a_least_and_a_most(minutes: int) -> None:
    with pytest.raises(ConfigError, match="DUPLICATE_WINDOW_MINUTES: The duplicate window must be between 1 minute"):
        load_settings(duplicate_window_minutes=minutes)


@pytest.mark.parametrize("minutes", [1, 120, 10080])
def test_a_duplicate_window_in_range_is_kept(minutes: int) -> None:
    assert settings(duplicate_window_minutes=minutes).duplicate_window_minutes == minutes


def test_every_problem_of_the_tenant_line_is_reported_at_once() -> None:
    with pytest.raises(ConfigError) as error:
        load_settings(on_call_number="415", maintenance_rules="x", duplicate_window_minutes=0)
    assert str(error.value).count("\n") == 2


def test_the_template_lists_are_split_on_commas() -> None:
    config = settings(
        template_work_order="a, b",
        template_work_order_update="c",
        template_work_order_alert="d,e,f",
    )
    assert config.work_order_candidates() == ["a", "b"]
    assert config.work_order_update_candidates() == ["c"]
    assert config.work_order_alert_candidates() == ["d", "e", "f"]


def test_a_complete_tenant_configuration_has_no_warnings() -> None:
    full = tenant(
        sent_dm_api_key="k",
        sent_dm_webhook_secret="s",
        llm_api_key="l",
        sent_voice_agent_id="agent_1",
        front_desk_number="+12125550100",
        on_call_number="+12125550199",
        admin_password="a long enough password",
    )
    assert full.startup_warnings() == []


def test_a_tenant_line_without_an_on_call_number_is_warned() -> None:
    warnings = tenant().line_warnings()
    assert any(warning.startswith("ON_CALL_NUMBER is not set") for warning in warnings)
    assert any("flagged for the office" in warning for warning in warnings)
    assert tenant(on_call_number=ON_CALL).line_warnings() == []


def test_the_sample_business_name_is_flagged() -> None:
    warnings = settings(on_call_number=ON_CALL).line_warnings()
    assert any("BUSINESS_NAME is still Cedar Court Apartments" in warning for warning in warnings)
    assert settings(on_call_number=ON_CALL, business_name="Harbor View Apartments").line_warnings() == []


@pytest.mark.parametrize(
    "greeting",
    [
        "Hello, this is Cedar Court. I am an AI assistant.",
        "You have reached Cedar Court. This is an automated line.",
        "Thanks for calling. This is the virtual assistant.",
        "Cedar Court maintenance, AI line.",
    ],
)
def test_a_custom_greeting_that_names_the_ai_gets_no_warning(greeting: str) -> None:
    assert AI_DISCLOSURE.search(greeting)
    assert tenant(on_call_number=ON_CALL, greeting=greeting).line_warnings() == []


def test_a_custom_greeting_that_hides_the_ai_is_warned() -> None:
    warnings = tenant(on_call_number=ON_CALL, greeting="Cedar Court maintenance, how can I help?").line_warnings()
    assert warnings == ["GREETING does not say that the caller is talking to an AI. Add that to the greeting."]


def test_a_word_that_only_contains_ai_is_not_a_disclosure() -> None:
    assert AI_DISCLOSURE.search("Please wait while we repair the main drain.") is None


def test_line_warnings_are_part_of_the_startup_warnings() -> None:
    assert any("ON_CALL_NUMBER is not set" in warning for warning in tenant().startup_warnings())


def test_warnings_never_contain_the_on_call_number() -> None:
    text = " ".join(settings(on_call_number="+12125550123").startup_warnings())
    assert "2125550123" not in text


def test_the_default_greeting_tells_the_caller_it_is_an_ai_and_about_911() -> None:
    greeting = tenant().greeting_text()
    assert greeting == (
        "Thank you for calling Harbor View Apartments. I am an AI assistant for maintenance requests. "
        "If anyone is in danger, hang up and call 911. What is the problem?"
    )
    assert AI_DISCLOSURE.search(greeting)


def test_a_custom_greeting_wins() -> None:
    assert tenant(greeting="Hello there.").greeting_text() == "Hello there."


def test_every_template_file_ships_and_no_other() -> None:
    folder = resources.files("receptionist").joinpath("templates")
    names = {entry.name.removesuffix(".json") for entry in folder.iterdir() if entry.name.endswith(".json")}
    assert names == set(TEMPLATE_FILES)


def test_the_agent_may_transfer_to_the_front_desk_and_the_on_call_number() -> None:
    spec = AgentSpec("Line", "emma", "en-US", 600, 5, FRONT_DESK, on_call=ON_CALL)
    assert spec.targets == [FRONT_DESK, ON_CALL]
    body = agent_body(spec)
    assert body["tools"] == ["hangup", "transfer"]
    assert body["transfer_targets"] == [
        {"kind": "number", "value": FRONT_DESK},
        {"kind": "number", "value": ON_CALL},
    ]
    assert body["fallback"] == {"kind": "number", "value": ON_CALL}


def test_the_same_number_for_both_is_one_target() -> None:
    spec = AgentSpec("Line", "emma", "en-US", 600, 5, FRONT_DESK, on_call=FRONT_DESK)
    assert spec.targets == [FRONT_DESK]
    assert len(agent_body(spec)["transfer_targets"]) == 1


def test_an_on_call_number_alone_is_a_target_and_the_fallback() -> None:
    body = agent_body(AgentSpec("Line", "emma", "en-US", 600, 5, None, on_call=ON_CALL))
    assert body["transfer_targets"] == [{"kind": "number", "value": ON_CALL}]
    assert body["fallback"] == {"kind": "number", "value": ON_CALL}


def test_without_any_number_the_agent_may_only_hang_up() -> None:
    body = agent_body(AgentSpec("Line", "emma", "en-US", 600, 5))
    assert body["tools"] == ["hangup"]
    assert "transfer_targets" not in body


def test_the_cli_agent_record_includes_the_on_call_number() -> None:
    spec = cli.agent_spec(tenant(front_desk_number=FRONT_DESK, on_call_number=ON_CALL))
    assert spec.on_call == ON_CALL
    assert spec.targets == [FRONT_DESK, ON_CALL]


def test_the_manager_falls_back_to_the_on_call_team(world: World) -> None:
    assert world.state.manager.fallback() == (ON_CALL, "the on-call team")
    limits = world.state.manager.limits()
    assert (limits.front_desk, limits.fallback_name) == (ON_CALL, "the on-call team")


def test_the_manager_falls_back_to_the_front_desk_without_an_on_call_number(
    make_world: Callable[..., World],
) -> None:
    world = make_world(on_call_number="")
    assert world.state.manager.fallback() == (FRONT_DESK, "the front desk")


def test_the_manager_has_no_fallback_without_any_number(make_world: Callable[..., World]) -> None:
    world = make_world(front_desk_number="", on_call_number="")
    assert world.state.manager.fallback() == (None, "the front desk")


def test_the_shipped_env_example_lists_the_new_settings() -> None:
    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
    for name in (
        "MAINTENANCE_RULES",
        "ON_CALL_NUMBER",
        "DUPLICATE_WINDOW_MINUTES",
        "TEMPLATE_WORK_ORDER",
        "TEMPLATE_WORK_ORDER_UPDATE",
        "TEMPLATE_WORK_ORDER_ALERT",
    ):
        assert name in text
    assert "RECEPTIONIST_MODE" not in text  # the product has one line
    sample = next(line for line in text.splitlines() if "MAINTENANCE_RULES=" in line)
    assert sample.lstrip("# ").removeprefix("MAINTENANCE_RULES=") == DEFAULT_MAINTENANCE_RULES


def test_the_template_files_are_valid_sent_definitions() -> None:
    folder = resources.files("receptionist").joinpath("templates")
    for name in TEMPLATE_FILES:
        definition = json.loads(folder.joinpath(f"{name}.json").read_text(encoding="utf-8"))
        assert definition["name"] == name
        assert definition["category"] == "UTILITY"
        assert definition["language"] == "en_US"
        body = definition["definition"]["body"]["multiChannel"]
        variables = body["variables"]
        assert [variable["id"] for variable in variables] == list(range(len(variables)))
        assert all(variable["type"] == "variable" for variable in variables)
        for variable in variables:
            assert f"{{{{{variable['id']}:variable}}}}" in body["template"]
            assert variable["props"]["variableType"] == "text"
            assert variable["props"]["sample"]
        assert body["template"].count(":variable}}") == len(variables)


SCHEDULE = "Mon-Thu:+12125550100; Fri-Sun:+12125550101"
MON = "+12125550100"
FRI = "+12125550101"


def test_the_on_call_schedule_defaults_to_empty_and_accepts_ranges() -> None:
    assert "on_call_schedule" in Settings.model_fields
    assert settings().on_call_schedule == ""
    assert settings(on_call_schedule="  ").on_call_schedule == ""
    assert settings(on_call_schedule=SCHEDULE).on_call_schedule == SCHEDULE


@pytest.mark.parametrize("value", ["Funday:+12125550100", "Mon:", "Mon:+1415"])
def test_a_malformed_on_call_schedule_stops_startup_and_names_the_entry(value: str) -> None:
    assert "on_call_schedule" in Settings.model_fields
    with pytest.raises(ConfigError) as error:
        load_settings(on_call_schedule=value)
    message = str(error.value)
    assert message.startswith("ON_CALL_SCHEDULE: ")
    assert value in message
    if value == "Mon:+1415":
        assert "full international number" in message


def test_a_scheduled_number_error_suggests_the_full_number() -> None:
    assert "on_call_schedule" in Settings.model_fields
    with pytest.raises(ConfigError) as error:
        load_settings(on_call_schedule="Mon:415-555-0100")
    message = str(error.value)
    assert message.startswith("ON_CALL_SCHEDULE: ")
    assert "Mon:415-555-0100" in message
    assert "Did you mean +14155550100?" in message


def test_a_weekday_listed_twice_in_the_schedule_is_refused() -> None:
    assert "on_call_schedule" in Settings.model_fields
    with pytest.raises(ConfigError) as error:
        load_settings(on_call_schedule="Mon-Thu:+12125550100; Wed:+12125550101")
    message = str(error.value)
    assert message.startswith("ON_CALL_SCHEDULE: ")
    assert "Wed:+12125550101" in message


def test_the_schedule_resolves_the_on_call_number_from_settings() -> None:
    assert "on_call_schedule" in Settings.model_fields
    config = settings(on_call_number=ON_CALL, on_call_schedule="Fri-Sun:+12125550101")
    schedule = config.build_schedule()
    assert schedule.on_call_number(datetime(2026, 12, 4, 15, tzinfo=UTC), config.on_call_number) == FRI
    assert schedule.on_call_number(datetime(2026, 12, 7, 15, tzinfo=UTC), config.on_call_number) == ON_CALL


def test_warnings_never_contain_scheduled_on_call_numbers() -> None:
    assert "on_call_schedule" in Settings.model_fields
    config = settings(on_call_schedule=SCHEDULE)
    assert not any(warning.startswith("ON_CALL_NUMBER is not set") for warning in config.line_warnings())
    text = " ".join(config.startup_warnings())
    assert "2125550100" not in text
    assert "2125550101" not in text


def test_the_agent_includes_every_scheduled_on_call_number_as_a_target() -> None:
    assert "scheduled_on_call" in {field.name for field in dataclasses.fields(AgentSpec)}
    spec = AgentSpec(
        "Line",
        "emma",
        "en-US",
        600,
        5,
        FRONT_DESK,
        on_call=ON_CALL,
        scheduled_on_call=(MON, FRI),
    )
    assert spec.targets == [FRONT_DESK, ON_CALL, MON, FRI]
    body = agent_body(spec)
    assert body["transfer_targets"] == [
        {"kind": "number", "value": FRONT_DESK},
        {"kind": "number", "value": ON_CALL},
        {"kind": "number", "value": MON},
        {"kind": "number", "value": FRI},
    ]


def test_the_cli_agent_record_lists_scheduled_on_call_numbers() -> None:
    assert "on_call_schedule" in Settings.model_fields
    spec = cli.agent_spec(tenant(front_desk_number=FRONT_DESK, on_call_number=ON_CALL, on_call_schedule=SCHEDULE))
    assert spec.scheduled_on_call == (MON, FRI)
    assert spec.targets == [FRONT_DESK, ON_CALL, MON, FRI]


def test_a_schedule_alone_is_a_target_and_the_fallback() -> None:
    assert "scheduled_on_call" in {field.name for field in dataclasses.fields(AgentSpec)}
    body = agent_body(AgentSpec("Line", "emma", "en-US", 600, 5, scheduled_on_call=(MON, FRI)))
    assert body["transfer_targets"] == [{"kind": "number", "value": MON}, {"kind": "number", "value": FRI}]
    assert body["fallback"] == {"kind": "number", "value": MON}


def test_readiness_shows_the_masked_number_on_call_now() -> None:
    assert "on_call_schedule" in Settings.model_fields
    config = tenant(front_desk_number=FRONT_DESK, on_call_number=ON_CALL, on_call_schedule=SCHEDULE)
    friday = check_on_call(config, now=datetime(2026, 12, 4, 15, tzinfo=UTC))
    assert friday.status == OK
    assert "on call now" in friday.detail.lower()
    assert mask_phone(FRI) in friday.detail
    assert FRI not in friday.detail
    monday = check_on_call(config, now=datetime(2026, 12, 7, 15, tzinfo=UTC))
    assert mask_phone(MON) in monday.detail
    assert MON not in monday.detail


def test_readiness_keeps_the_default_detail_without_a_schedule() -> None:
    check = check_on_call(tenant(on_call_number=ON_CALL))
    assert check.detail == "Emergencies go to +1 *** *** 0188."


def test_admin_readiness_uses_the_app_clock_for_the_on_call_number(make_env: Callable[..., Env]) -> None:
    assert "on_call_schedule" in Settings.model_fields
    clock = FakeClock(datetime(2026, 12, 4, 15, tzinfo=UTC))
    env = make_env(
        say("ok"),
        clock=clock,
        front_desk_number=FRONT_DESK,
        on_call_number=ON_CALL,
        on_call_schedule=SCHEDULE,
    )
    env.admin.agents = [
        AgentInfo(
            id=AGENT_ID,
            name="Cedar Court Apartments receptionist",
            session_type="text",
            tools=["hangup", "transfer"],
            transfer_targets=[FRONT_DESK, ON_CALL, MON, FRI],
            fallback=ON_CALL,
        )
    ]
    body = env.client.get("/api/admin/readiness").json()
    check = next(item for item in body["checks"] if item["id"] == "on_call")
    assert check["status"] == OK
    assert "on call now" in check["detail"].lower()
    assert mask_phone(FRI) in check["detail"]
    assert FRI not in check["detail"]
    clock.set(datetime(2026, 12, 7, 15, tzinfo=UTC))
    body = env.client.get("/api/admin/readiness").json()
    check = next(item for item in body["checks"] if item["id"] == "on_call")
    assert mask_phone(MON) in check["detail"]
    assert MON not in check["detail"]


def test_the_agent_must_include_scheduled_on_call_numbers() -> None:
    assert "on_call_schedule" in Settings.model_fields
    config = tenant(
        sent_voice_agent_id=AGENT_ID,
        front_desk_number=FRONT_DESK,
        on_call_number=ON_CALL,
        on_call_schedule=SCHEDULE,
    )
    incomplete = AgentInfo(
        id=AGENT_ID,
        name=config.agent_name,
        session_type="text",
        tools=["hangup", "transfer"],
        transfer_targets=[FRONT_DESK, ON_CALL],
        fallback=ON_CALL,
    )
    check, _ = check_agent(config, [incomplete])
    assert check.status == WARN
    assert mask_phone(FRI) in check.detail
    assert FRI not in check.detail
    assert check.fix is not None
    assert "scheduled on-call" in check.fix
    complete = dataclasses.replace(incomplete, transfer_targets=[FRONT_DESK, ON_CALL, MON, FRI])
    check, _ = check_agent(config, [complete])
    assert check.status == OK


def test_uncovered_on_call_days_is_empty_with_fallback_number() -> None:
    config = tenant(on_call_number=ON_CALL, on_call_schedule="Mon-Fri:+12125550100")
    assert config.uncovered_on_call_days() == []


def test_uncovered_on_call_days_is_empty_without_schedule() -> None:
    config = tenant(on_call_schedule="")
    assert config.uncovered_on_call_days() == []


def test_uncovered_on_call_days_names_saturday_and_sunday_for_mon_fri() -> None:
    config = tenant(on_call_schedule="Mon-Fri:+12125550100")
    assert config.uncovered_on_call_days() == ["Saturday", "Sunday"]


def test_uncovered_on_call_days_names_one_missing_day() -> None:
    config = tenant(on_call_schedule="Mon-Tue:+12125550100; Thu-Sun:+12125550101")
    assert config.uncovered_on_call_days() == ["Wednesday"]


def test_line_warnings_names_uncovered_days_without_fallback() -> None:
    config = tenant(on_call_schedule="Mon-Fri:+12125550100")
    warnings = config.line_warnings()
    new_warnings = [w for w in warnings if "ON_CALL_SCHEDULE has no number" in w]
    assert len(new_warnings) == 1
    assert "Saturday and Sunday" in new_warnings[0]


def test_line_warnings_no_new_warning_when_schedule_covers_all_days() -> None:
    config = tenant(on_call_schedule="Mon-Sun:+12125550100")
    warnings = config.line_warnings()
    assert not any("ON_CALL_SCHEDULE has no number" in w for w in warnings)


def test_line_warnings_no_new_warning_when_fallback_is_set() -> None:
    config = tenant(on_call_number=ON_CALL, on_call_schedule="Mon-Fri:+12125550100")
    warnings = config.line_warnings()
    assert not any("ON_CALL_SCHEDULE has no number" in w for w in warnings)


def test_line_warnings_do_not_contain_phone_numbers() -> None:
    config = tenant(on_call_schedule="Mon-Fri:+12125550100")
    text = " ".join(config.line_warnings())
    assert "2125550100" not in text
