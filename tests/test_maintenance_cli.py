"""The readiness checks, the doctor, the templates command and the agent command of the maintenance line."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any

import pytest
from pytz import UTC  # type: ignore[import-untyped]

from receptionist import cli
from receptionist.cli import ConsolePort, templates_command
from receptionist.config import Settings
from receptionist.readiness import FAIL, OK, SKIPPED, WARN, Check, check_on_call, overall, run_checks
from receptionist.sentclient import AgentInfo

from .conftest import AGENT_ID, FRONT_DESK, ON_CALL, FakeAdmin, FakeSms, healthy_admin


def tenant(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "business_name": "Cedar Court Apartments",
        "sent_dm_api_key": "key",
        "sent_voice_agent_id": AGENT_ID,
        "llm_api_key": "llm",
        "sent_dm_webhook_secret": "whsec_test",
        "front_desk_number": FRONT_DESK,
        "on_call_number": ON_CALL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def llm_ok() -> Check:
    return Check("llm", "Language model", OK, "answered")


def admin_with(targets: list[str]) -> FakeAdmin:
    admin = healthy_admin()
    admin.agents = [
        AgentInfo(
            id=AGENT_ID,
            name="Cedar Court Apartments receptionist",
            session_type="text",
            tools=["hangup", "transfer"],
            transfer_targets=targets,
            fallback=ON_CALL,
        )
    ]
    return admin


def sms_with(**statuses: str) -> FakeSms:
    sms = FakeSms()
    sms.statuses = dict(statuses)
    return sms


async def checks_of(settings: Settings, admin: FakeAdmin, sms: FakeSms) -> dict[str, Check]:
    found = await run_checks(settings, admin, sms, None, llm_check=llm_ok)
    return {check.id: check for check in found}


ALL_APPROVED = {
    "work_order_confirmation": "APPROVED",
    "work_order_update": "APPROVED",
    "work_order_alert": "APPROVED",
}


@pytest.mark.anyio
async def test_a_complete_tenant_setup_is_ready() -> None:
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with(**ALL_APPROVED))
    assert {check.status for check in found.values()} == {OK}
    assert found["on_call"].detail == "Emergencies go to +1 *** *** 0188."


@pytest.mark.anyio
async def test_the_tenant_line_checks_have_their_own_ids() -> None:
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with(**ALL_APPROVED))
    assert {"on_call", "sms_template_update", "sms_template_alert"} <= set(found)
    assert found["sms_template"].label == "Confirmation template"
    assert found["sms_template_update"].label == "Status update template"
    assert found["sms_template_alert"].label == "On-call alert template"


@pytest.mark.anyio
async def test_an_agent_that_cannot_transfer_to_the_on_call_number_is_a_warning() -> None:
    found = await checks_of(tenant(), admin_with([FRONT_DESK]), sms_with(**ALL_APPROVED))
    check = found["voice_agent"]
    assert check.status == WARN
    assert "cannot transfer to +1 *** *** 0199, +1 *** *** 0188" in check.detail
    assert check.fix == (
        "Run python -m receptionist.cli agent update so the front desk and the on-call number are transfer targets."
    )


@pytest.mark.anyio
async def test_an_agent_without_the_transfer_tool_is_a_warning_for_the_on_call_number() -> None:
    admin = admin_with([FRONT_DESK, ON_CALL])
    admin.agents = [dataclasses.replace(agent, tools=["hangup"]) for agent in admin.agents]  # type: ignore[union-attr]
    assert (await checks_of(tenant(), admin, sms_with(**ALL_APPROVED)))["voice_agent"].status == WARN


@pytest.mark.anyio
async def test_a_tenant_line_with_only_an_on_call_number_checks_only_that_target() -> None:
    found = await checks_of(tenant(front_desk_number=""), admin_with([ON_CALL]), sms_with(**ALL_APPROVED))
    assert found["voice_agent"].status == OK


@pytest.mark.anyio
async def test_a_missing_ticket_template_fails_and_names_the_setting() -> None:
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with())
    check = found["sms_template"]
    assert check.status == FAIL
    assert "No approved confirmation template (work_order_confirmation is missing)" in check.detail
    assert check.fix is not None
    assert "TEMPLATE_WORK_ORDER" in check.fix


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("check_id", "setting"),
    [("sms_template_update", "TEMPLATE_WORK_ORDER_UPDATE"), ("sms_template_alert", "TEMPLATE_WORK_ORDER_ALERT")],
)
async def test_a_missing_update_or_alert_template_is_only_a_warning(check_id: str, setting: str) -> None:
    approved = {"work_order_confirmation": "APPROVED"}
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with(**approved))
    assert found[check_id].status == WARN
    assert found[check_id].fix is not None
    assert setting in found[check_id].fix  # type: ignore[operator]
    assert found["sms_template"].status == OK


@pytest.mark.anyio
async def test_a_template_that_waits_for_review_is_named_with_its_state() -> None:
    approved = {**ALL_APPROVED, "work_order_update": "PENDING"}
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with(**approved))
    assert "work_order_update is PENDING" in found["sms_template_update"].detail


@pytest.mark.anyio
async def test_a_fallback_template_is_used_until_the_first_is_approved() -> None:
    settings = tenant(template_work_order="my_ticket,work_order_confirmation")
    found = await checks_of(settings, admin_with([FRONT_DESK, ON_CALL]), sms_with(**ALL_APPROVED, my_ticket="PENDING"))
    assert found["sms_template"].status == OK
    assert found["sms_template"].detail == "Using work_order_confirmation until my_ticket is approved. It is PENDING."


@pytest.mark.anyio
async def test_a_template_lookup_that_fails_is_one_failed_check() -> None:
    sms = sms_with(**ALL_APPROVED)
    sms.status_error = RuntimeError("Sent is down")
    found = await checks_of(tenant(), admin_with([FRONT_DESK, ON_CALL]), sms)
    assert found["sms_template"].status == FAIL
    assert "sms_template_update" not in found


@pytest.mark.anyio
async def test_the_checks_that_need_sent_are_skipped_without_a_key_and_that_includes_the_new_ones() -> None:
    found = await checks_of(tenant(sent_dm_api_key=""), healthy_admin(), FakeSms())
    assert found["sms_template_update"].status == SKIPPED
    assert found["sms_template_alert"].status == SKIPPED
    assert found["on_call"].status == OK


def test_a_missing_on_call_number_is_a_warning_with_a_fix() -> None:
    check = check_on_call(tenant(on_call_number=""))
    assert check.status == WARN
    assert "an emergency cannot be put through to a person" in check.detail
    assert check.fix is not None
    assert "ON_CALL_NUMBER" in check.fix


def test_an_on_call_number_is_shown_masked() -> None:
    check = check_on_call(tenant())
    assert check.status == OK
    assert ON_CALL not in check.detail


@pytest.mark.anyio
async def test_a_missing_on_call_number_makes_the_whole_setup_a_warning() -> None:
    found = await checks_of(tenant(on_call_number=""), admin_with([FRONT_DESK]), sms_with(**ALL_APPROVED))
    assert overall(list(found.values())) == WARN


@pytest.mark.anyio
async def test_the_checks_come_in_a_stable_order() -> None:
    found = await run_checks(
        tenant(), admin_with([FRONT_DESK, ON_CALL]), sms_with(**ALL_APPROVED), None, llm_check=llm_ok
    )
    ids = [check.id for check in found]
    assert ids.index("on_call") < ids.index("sms_sender") < ids.index("sms_template")
    assert ids.index("sms_template") < ids.index("sms_template_update") < ids.index("sms_template_alert")


def names(admin: FakeAdmin) -> list[str]:
    return [call[1] for call in admin.calls if call[0] == "create_template"]


def test_the_templates_command_creates_the_three_ticket_templates(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin()
    code = templates_command(tenant(), admin, sms_with())
    out = capsys.readouterr().out
    assert names(admin) == ["work_order_alert", "work_order_confirmation", "work_order_update"]
    assert "work_order_confirmation: created, status PENDING" in out
    assert "Ticket confirmation: none approved yet" in out
    assert "Status update: none approved yet" in out
    assert "On-call alert: none approved yet" in out
    assert code == 1


def test_the_templates_command_skips_what_exists_and_succeeds_when_all_are_approved(
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin = FakeAdmin()
    code = templates_command(tenant(), admin, sms_with(**ALL_APPROVED))
    out = capsys.readouterr().out
    assert names(admin) == []
    assert out.count("already exists, skipped") == 3
    assert "Ticket confirmation: work_order_confirmation" in out
    assert code == 0


def test_the_templates_command_fails_while_one_template_is_not_approved(capsys: pytest.CaptureFixture[str]) -> None:
    approved = {**ALL_APPROVED, "work_order_alert": "PENDING"}
    code = templates_command(tenant(), FakeAdmin(), sms_with(**approved))
    assert "On-call alert: none approved yet" in capsys.readouterr().out
    assert code == 1


def test_the_templates_command_uses_the_names_from_the_settings(capsys: pytest.CaptureFixture[str]) -> None:
    settings = tenant(template_work_order="work_order_confirmation,fallback_name")
    code = templates_command(settings, FakeAdmin(), sms_with(**ALL_APPROVED, fallback_name="APPROVED"))
    assert "Ticket confirmation: work_order_confirmation" in capsys.readouterr().out
    assert code == 0


def test_creating_the_agent__asks_for_both_transfer_targets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin = FakeAdmin()
    code = cli.agent_command(tenant(), admin, "create", sandbox=True, yes=False)
    assert code == 0
    [call] = [call for call in admin.calls if call[0] == "create_agent"]
    assert call[1].targets == [FRONT_DESK, ON_CALL]
    assert call[1].on_call == ON_CALL
    assert f"transfer targets: {FRONT_DESK}, {ON_CALL}" in capsys.readouterr().out


def test_updating_the_agent__keeps_the_on_call_target() -> None:
    admin = admin_with([FRONT_DESK])
    settings = tenant()
    assert cli.agent_command(settings, admin, "update", sandbox=True, yes=False) == 0
    [call] = [call for call in admin.calls if call[0] == "update_agent"]
    assert call[2].targets == [FRONT_DESK, ON_CALL]


def test_the_chat_console_names_the_on_call_team(capsys: pytest.CaptureFixture[str]) -> None:
    import asyncio

    port = ConsolePort({ON_CALL: "the on-call team"})
    asyncio.run(port.transfer(ON_CALL))
    asyncio.run(ConsolePort().transfer(FRONT_DESK))
    out = capsys.readouterr().out
    assert "[The call would be transferred to the on-call team, +1 *** *** 0188.]" in out
    assert "[The call would be transferred to the front desk, +1 *** *** 0199.]" in out


def test_check_on_call_warns_on_wednesday_when_weekend_uncovered() -> None:
    config = tenant(on_call_number="", on_call_schedule="Mon-Fri:+12125550100")
    check = check_on_call(config, now=datetime(2026, 12, 2, 15, tzinfo=UTC))
    assert check.status == WARN
    assert "Saturday and Sunday" in check.detail
