"""Checks on the static admin UI that need no browser."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "receptionist" / "static"
JS_FILES = sorted((STATIC / "js").glob("*.js"))
HTML_FILES = sorted(STATIC.glob("*.html"))
TEXT_FILES = [*HTML_FILES, *sorted((STATIC / "css").glob("*.css")), *JS_FILES]


def run_format(expression: str) -> object:
    """Evaluates a JS expression against js/format.js in Node and returns the parsed JSON result."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = (
        f"import * as f from {json.dumps((STATIC / 'js' / 'format.js').as_uri())};"
        f"console.log(JSON.stringify({expression}));"
    )
    done = subprocess.run(
        [node, "--input-type=module", "-e", source],
        capture_output=True,
        text=True,
        check=True,
        env={"TZ": "UTC", "LANG": "en_US.UTF-8", "PATH": ""},
    )
    return json.loads(done.stdout)


def test_expected_files_exist() -> None:
    for name in ("index.html", "login.html", "css/app.css", "js/dashboard.js", "js/login.js", "js/format.js"):
        assert (STATIC / name).is_file(), name


def test_format_duration() -> None:
    result = run_format("[f.formatDuration(125), f.formatDuration(45), f.formatDuration(120), f.formatDuration(0)]")
    assert result == ["2 min 5 s", "45 s", "2 min", "0 s"]


def test_format_duration_missing_values() -> None:
    assert run_format("[f.formatDuration(null), f.formatDuration(-3), f.formatDuration(undefined)]") == ["", "", ""]


def test_format_date_time() -> None:
    assert run_format("f.formatDateTime('2026-12-08T10:00:00Z')") == "Dec 8, 10:00 AM"
    assert run_format("[f.formatDateTime(null), f.formatDateTime('not a date')]") == ["", ""]


def test_times_use_the_business_time_zone_once_it_is_set() -> None:
    expression = (
        "(f.setTimeZone('America/New_York'), "
        "[f.formatDateTime('2026-12-08T15:00:00Z'), f.formatClock('2026-12-08T15:00:05Z')])"
    )
    assert run_format(expression) == ["Dec 8, 10:00 AM", "10:00:05 AM"]


def test_call_status_and_outcome_tones() -> None:
    expression = (
        "[f.callStatusTone('completed'), f.callStatusTone('failed'), f.callStatusTone('in_progress'),"
        " f.outcomeTone('booked'), f.outcomeTone('transferred'), f.outcomeTone('cancelled'), f.outcomeTone(null)]"
    )
    assert run_format(expression) == ["good", "bad", "info", "good", "info", "", ""]


def test_text_status_tones() -> None:
    statuses = ["delivered", "read", "sent", "queued", "failed", "blocked", "filtered", "cancelled"]
    expression = "[" + ",".join(f"f.textStatusTone('{status}')" for status in statuses) + "]"
    assert run_format(expression) == ["good", "good", "info", "info", "bad", "bad", "bad", ""]


def test_agent_and_check_tones() -> None:
    expression = (
        "[f.agentTone('connected'), f.agentTone('connecting'), f.agentTone('not_running'), f.agentTone('refused'),"
        " f.checkTone('ok'), f.checkTone('warn'), f.checkTone('fail'), f.checkTone('skipped')]"
    )
    assert run_format(expression) == ["good", "warn", "warn", "bad", "good", "warn", "bad", ""]


def test_call_filters() -> None:
    expression = (
        "[f.callNeedsAttention({status:'failed',endReason:null}),"
        " f.callNeedsAttention({status:'completed',endReason:'session_lost'}),"
        " f.callNeedsAttention({status:'completed',endReason:'caller_hung_up'}),"
        " f.callIsBooking({outcome:'rescheduled'}), f.callIsBooking({outcome:'transferred'}),"
        " f.callIsBooking({outcome:null})]"
    )
    assert run_format(expression) == [True, True, False, True, False, False]


def test_resend_rules() -> None:
    expression = (
        "[f.canResend({upcoming:true,smsStatus:'failed'}), f.canResend({upcoming:true,smsStatus:'pending'}),"
        " f.canResend({upcoming:true,smsStatus:'delivered'}), f.canResend({upcoming:false,smsStatus:'failed'}),"
        " f.appointmentNeedsAttention({upcoming:true,smsStatus:'blocked'}),"
        " f.appointmentNeedsAttention({upcoming:false,smsStatus:'blocked'}),"
        " f.appointmentNeedsAttention({upcoming:true,smsStatus:'cancelled'})]"
    )
    assert run_format(expression) == [True, True, False, False, True, False, False]


def test_html_references_existing_static_assets() -> None:
    pattern = re.compile(r'(?:src|href)="([^"]+)"')
    for page in HTML_FILES:
        references = [ref for ref in pattern.findall(page.read_text()) if not ref.startswith("data:")]
        assert references, page.name
        for ref in references:
            assert ref.startswith("/static/"), f"{page.name}: {ref}"
            assert (STATIC / ref.removeprefix("/static/")).is_file(), f"{page.name}: {ref}"


def test_every_page_is_noindex() -> None:
    for page in HTML_FILES:
        assert '<meta name="robots" content="noindex">' in page.read_text(), page.name


def test_js_imports_resolve() -> None:
    pattern = re.compile(r"""from\s+['"](\./[^'"]+)['"]""")
    for script in JS_FILES:
        for target in pattern.findall(script.read_text()):
            assert (script.parent / target).is_file(), f"{script.name}: {target}"


def test_js_never_writes_raw_html() -> None:
    banned = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML")
    for script in JS_FILES:
        assert banned.search(script.read_text()) is None, script.name


def test_element_ids_used_by_scripts_exist_in_pages() -> None:
    markup = "\n".join(page.read_text() for page in HTML_FILES)
    ids = set(re.findall(r'id="([^"]+)"', markup))
    used: set[str] = set()
    for script in JS_FILES:
        used.update(re.findall(r"""\$\(\s*['"]#([\w-]+)['"]""", script.read_text()))
    assert used
    assert used <= ids, sorted(used - ids)


def test_no_external_urls() -> None:
    url = re.compile(r"https?://[^\s\"'`)]+")
    for path in TEXT_FILES:
        for match in url.finditer(path.read_text()):
            allowed = match.group(0) == "http://www.w3.org/2000/svg"
            assert allowed, f"{path.name}: {match.group(0)}"
