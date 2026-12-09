"""The templates command with templates that already exist, including drafts whose review submission failed."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from receptionist import cli
from receptionist.cli import templates_command
from receptionist.config import Settings
from receptionist.errors import explain_exception
from receptionist.sentclient import TemplateInfo

from .conftest import ON_CALL, FakeAdmin, FakeSms
from .sentapi import failure, ok, page
from .standin import StandIn
from .test_maintenance_cli import ALL_APPROVED, names, sms_with, tenant
from .test_sms import api_error

NAMES = ("work_order_alert", "work_order_confirmation", "work_order_update")


@pytest.fixture
def server() -> Iterator[StandIn]:
    standin = StandIn().start()
    yield standin
    standin.stop()


def drafted(name: str, **statuses: str) -> FakeSms:
    return sms_with(**{**ALL_APPROVED, name: "DRAFT", **statuses})


def submitted(admin: FakeAdmin) -> list[tuple[Any, ...]]:
    return [call for call in admin.calls if call[0] == "submit_template"]


def test_a_draft_is_submitted_for_review_again(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin(templates=[TemplateInfo("tpl_1", "work_order_alert", "DRAFT", 10.0)])
    code = templates_command(tenant(), admin, drafted("work_order_alert"))
    out = capsys.readouterr().out
    assert submitted(admin) == [("submit_template", "tpl_1", "work_order_alert")]
    assert names(admin) == []
    assert "work_order_alert: was a draft, submitted for review, status PENDING" in out
    assert out.count("already exists, skipped") == 2
    assert "On-call alert: none approved yet" in out
    assert "Ticket confirmation: work_order_confirmation" in out
    assert code == 1


def test_approved_and_pending_templates_are_skipped_without_a_lookup(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin()
    code = templates_command(tenant(), admin, sms_with(**{**ALL_APPROVED, "work_order_alert": "PENDING"}))
    out = capsys.readouterr().out
    assert admin.calls == []
    assert out.count("already exists, skipped") == 3
    assert "was a draft" not in out
    assert code == 1


def test_a_refused_resubmission_prints_the_reason_and_the_command_goes_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusal = api_error(429, "BUSINESS_002")
    admin = FakeAdmin(templates=[TemplateInfo("tpl_1", "work_order_confirmation", "DRAFT", 10.0)], submit_error=refusal)
    code = templates_command(tenant(), admin, drafted("work_order_confirmation"))
    out = capsys.readouterr().out
    assert f"work_order_confirmation: {explain_exception(refusal).text()}" in out
    assert "submitted for review" not in out
    assert "Status update: work_order_update" in out
    assert "Ticket confirmation: none approved yet" in out
    assert code == 1


def test_a_refusal_alone_makes_the_exit_code_non_zero(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin(
        templates=[TemplateInfo("tpl_1", "work_order_alert", "DRAFT", 10.0)],
        submit_error=api_error(429, "BUSINESS_002"),
    )
    sms = drafted("work_order_alert")
    settings = tenant(template_work_order_alert="work_order_alert,work_order_confirmation")
    assert templates_command(settings, admin, sms) == 1
    assert "On-call alert: work_order_confirmation" in capsys.readouterr().out


def test_with_duplicates_only_the_newest_draft_is_submitted(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin(
        templates=[
            TemplateInfo("old", "work_order_update", "DRAFT", 10.0),
            TemplateInfo("newest", "work_order_update", "DRAFT", 30.0),
            TemplateInfo("middle", "work_order_update", "REJECTED", 20.0),
        ]
    )
    templates_command(tenant(), admin, drafted("work_order_update"))
    out = capsys.readouterr().out
    assert submitted(admin) == [("submit_template", "newest", "work_order_update")]
    update_lines = [line for line in out.splitlines() if line.startswith("work_order_update:")]
    assert update_lines == ["work_order_update: 3 copies exist, newest draft submitted for review, status PENDING"]


def test_a_draft_that_is_gone_from_the_list_is_skipped(capsys: pytest.CaptureFixture[str]) -> None:
    admin = FakeAdmin()
    templates_command(tenant(), admin, drafted("work_order_update"))
    assert "work_order_update: already exists, skipped" in capsys.readouterr().out
    assert submitted(admin) == []


def settings_for(server: StandIn) -> Settings:
    return Settings(
        _env_file=None, sent_dm_api_key="key", sent_base_url=server.url, on_call_number=ON_CALL, llm_api_key="llm"
    )


def draft_routes(server: StandIn) -> None:
    listing = [
        {"id": "tpl_a", "name": "work_order_alert", "status": "APPROVED"},
        {"id": "tpl_c", "name": "work_order_confirmation", "status": "APPROVED"},
        {"id": "tpl_old", "name": "work_order_update", "status": "DRAFT", "created_at": "2026-12-01T10:00:00Z"},
        {"id": "tpl_new", "name": "work_order_update", "status": "DRAFT", "created_at": "2026-12-02T10:00:00Z"},
    ]
    server.on("GET", "/v3/templates", page("templates", listing))


def test_the_command_updates_the_newest_draft_with_its_definition_and_submit_for_review(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_routes(server)
    server.on("PUT", "/v3/templates/tpl_new", ok({"id": "tpl_new", "name": "work_order_update", "status": "PENDING"}))
    code = cli.main(["templates"], settings=settings_for(server))
    out = capsys.readouterr().out
    [request] = server.sent("PUT", "/v3/templates/tpl_new")
    assert request.body["name"] == "work_order_update"
    assert request.body["category"] == "UTILITY"
    assert request.body["language"] == "en_US"
    assert request.body["submit_for_review"] is True
    assert "body" in request.body["definition"]
    assert server.sent("POST", "/v3/templates") == []
    assert "work_order_update: 2 copies exist, newest draft submitted for review, status PENDING" in out
    assert "Status update: none approved yet" in out
    assert code == 1


def test_the_command_reports_the_rate_limit_when_sent_refuses_the_submission(
    server: StandIn, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_routes(server)
    server.on("PUT", "/v3/templates/tpl_new", failure(429, "BUSINESS_002", "Too many template submissions"))
    code = cli.main(["templates"], settings=settings_for(server))
    out = capsys.readouterr().out
    assert any(line.startswith("work_order_update: ") and "submitted" not in line for line in out.splitlines())
    assert "Ticket confirmation: work_order_confirmation" in out
    assert code == 1
