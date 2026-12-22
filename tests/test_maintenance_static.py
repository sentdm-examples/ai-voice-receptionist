"""Checks on the work orders part of the admin UI that need no browser: a node run against a tiny stand-in DOM."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from receptionist.api import admin

STATIC = Path(__file__).resolve().parent.parent / "receptionist" / "static"
JS = STATIC / "js"

REMOVED_FILES = ("js/appointments.js", "js/appointment-details.js", "js/maintenance.js")
PAGE_IDS = (
    "work-orders",
    "work-order-tabs",
    "work-order-dialog",
    "work-order-title",
    "work-order-body",
    "work-order-close",
    "stat-calls",
    "stat-active",
    "stat-open",
    "stat-emergencies",
    "stat-office",
    "stat-failed",
)

DOM = """
class FakeNode {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.className = '';
    this.style = { setProperty() {} }; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  append(...kids) { for (const kid of kids) this.children.push(typeof kid === 'string' ? { text: kid } : kid); }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  set textContent(value) { this.children = value === '' ? [] : [{ text: String(value) }]; }
  get textContent() { return this.children.map((kid) => ('text' in kid ? kid.text : kid.textContent)).join(''); }
}
globalThis.document = { createElement: (tag) => new FakeNode(tag), createElementNS: (_ns, tag) => new FakeNode(tag) };
const tags = (node, found = new Set()) => {
  if ('text' in node) return found;
  found.add(node.tag);
  node.children.forEach((kid) => tags(kid, found));
  return found;
};
"""


def run_node(script: str) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = f"{DOM}\n{script}"
    done = subprocess.run(
        [node, "--input-type=module", "-e", source],
        capture_output=True,
        text=True,
        check=True,
        env={"TZ": "UTC", "LANG": "en_US.UTF-8", "PATH": ""},
    )
    return json.loads(done.stdout)


MODULES = {"w": "workorders", "f": "format", "c": "calls"}


def imports(*names: str) -> str:
    return "\n".join(f"import * as {name} from {json.dumps((JS / f'{MODULES[name]}.js').as_uri())};" for name in names)


def order(**fields: object) -> str:
    base = {
        "ticket": "WO-1001",
        "tenantName": "Maria Lopez",
        "unit": "4B",
        "category": "Pests",
        "urgency": "routine",
        "action": "next_day",
        "status": "open",
        "open": True,
        "phone": "+1 *** *** 0100",
        "callbackPhone": "+1 *** *** 0100",
        "needsOffice": False,
        "needsOfficeReason": None,
        "smsStatus": "queued",
        "smsReason": None,
        "smsChannel": None,
        "callId": "call_1",
        "revision": 1,
        "createdAt": "2026-12-02T15:00:00Z",
        "updatedAt": "2026-12-02T15:00:00Z",
    }
    return json.dumps({**base, **fields})


def test_the_work_order_scripts_and_the_removed_ones() -> None:
    for name in ("workorders.js", "workorder-details.js", "dashboard.js", "calls.js", "call-details.js"):
        assert (JS / name).is_file(), name
    for name in REMOVED_FILES:
        assert not (STATIC / name).exists(), name


def test_the_page_has_the_work_order_section_and_its_ids() -> None:
    page = (STATIC / "index.html").read_text()
    ids = set(re.findall(r'id="([^"]+)"', page))
    for name in PAGE_IDS:
        assert name in ids, name
    assert "Work orders" in page
    assert "Open work orders" in page


def test_the_dashboard_reads_the_work_order_routes_and_has_no_mode_switch() -> None:
    dashboard = (JS / "dashboard.js").read_text()
    assert "'/api/admin/work-orders'" in dashboard
    assert "config.mode" not in dashboard
    assert "/api/admin/appointments" not in dashboard


def test_the_work_order_scripts_only_call_routes_that_exist() -> None:
    routes = {route.path for route in admin.routes}  # type: ignore[attr-defined]
    used: set[str] = set()
    for name in ("dashboard.js", "workorder-details.js"):
        for found in re.findall(r"['`](/api/admin/work-orders[^'`]*)['`]", (JS / name).read_text()):
            used.add(re.sub(r"\$\{[^}]*\}", "{ticket}", found))
    assert used == {
        "/api/admin/work-orders",
        "/api/admin/work-orders.csv",
        "/api/admin/work-orders/{ticket}",
        "/api/admin/work-orders/{ticket}/status",
        "/api/admin/work-orders/{ticket}/resend-text",
    }
    assert used <= routes


def test_the_status_form_has_a_label_that_points_at_its_select() -> None:
    text = (JS / "workorder-details.js").read_text()
    assert "id: 'work-order-status'" in text
    assert "for: 'work-order-status'" in text


def test_every_button_of_the_work_order_list_has_an_accessible_name() -> None:
    text = (JS / "workorders.js").read_text()
    assert "'aria-label': `Details for ${order.ticket}, unit ${order.unit}`" in text


def test_the_new_styles_exist() -> None:
    css = (STATIC / "css" / "app.css").read_text()
    for selector in (".stats", ".wo-form", ".wo-text", ".wo-safety"):
        assert selector in css


def test_the_resend_rules_match_the_server() -> None:
    from receptionist.sms import RETRYABLE_TEXT

    text = (JS / "workorders.js").read_text()
    match = re.search(r"RESEND_STATUSES = new Set\(\[([^\]]*)\]\)", text)
    assert match is not None
    assert set(re.findall(r"'(\w+)'", match.group(1))) == set(RETRYABLE_TEXT)


def test_the_statuses_match_the_server() -> None:
    from receptionist.workorders import STATUSES

    assert run_node(f"{imports('w')}\nconsole.log(JSON.stringify(w.STATUSES));") == list(STATUSES)


def test_the_tabs_filter_open_tickets_and_the_ones_that_need_attention() -> None:
    tickets = [
        order(ticket="WO-1001"),
        order(ticket="WO-1002", status="resolved", open=False, needsOffice=True),
        order(ticket="WO-1003", needsOffice=True),
        order(ticket="WO-1004", smsStatus="failed"),
        order(ticket="WO-1005", smsStatus="failed", status="cancelled", open=False),
        order(ticket="WO-1006", smsStatus="delivered"),
    ]
    script = f"""{imports("w")}
const all = [{",".join(tickets)}];
const pick = (id) => w.WORK_ORDER_TABS.find((tab) => tab.id === id).match;
console.log(JSON.stringify(Object.fromEntries(['open', 'attention', 'all'].map((id) => [id, all.filter(pick(id)).map((x) => x.ticket)]))));
"""
    assert run_node(script) == {
        "open": ["WO-1001", "WO-1003", "WO-1004", "WO-1006"],
        "attention": ["WO-1003", "WO-1004"],
        "all": ["WO-1001", "WO-1002", "WO-1003", "WO-1004", "WO-1005", "WO-1006"],
    }


def test_the_tabs_are_open_needs_attention_and_all() -> None:
    script = f"{imports('w')}\nconsole.log(JSON.stringify(w.WORK_ORDER_TABS.map((tab) => tab.label)));"
    assert run_node(script) == ["Open", "Needs attention", "All"]


def test_tones_and_labels() -> None:
    script = f"""{imports("w")}
console.log(JSON.stringify([
  w.urgencyTone('emergency'), w.urgencyTone('urgent'), w.urgencyTone('routine'),
  w.workOrderStatusTone('resolved'), w.workOrderStatusTone('in_progress'), w.workOrderStatusTone('scheduled'), w.workOrderStatusTone('open'),
  w.urgencyLabel('emergency'), w.urgencyLabel('other'),
  w.statusLabel('in_progress'), w.statusLabel('cancelled'), w.statusLabel('new_state'),
]));"""
    assert run_node(script) == [
        "bad",
        "warn",
        "",
        "good",
        "info",
        "info",
        "",
        "Emergency",
        "other",
        "In progress",
        "Cancelled",
        "new state",
    ]


def test_resend_is_offered_only_for_texts_that_can_be_sent_again() -> None:
    statuses = [
        "failed",
        "blocked",
        "filtered",
        "cancelled",
        "pending",
        "queued",
        "sent",
        "delivered",
        "read",
        "skipped",
    ]
    script = f"""{imports("w")}
console.log(JSON.stringify({json.dumps(statuses)}.map((smsStatus) => w.canResendWorkOrderText({{ smsStatus }}))));"""
    assert run_node(script) == [True, True, True, True, True, False, False, False, False, False]


def test_the_list_keeps_the_order_of_the_server_and_names_each_ticket() -> None:
    tickets = [
        order(ticket="WO-1004", urgency="emergency"),
        order(ticket="WO-1002", urgency="urgent"),
        order(ticket="WO-1001"),
    ]
    script = f"""{imports("w")}
const container = new FakeNode('div');
w.renderWorkOrders(container, [{",".join(tickets)}], 'open', false, () => {{}});
const rows = container.children[0].children;
console.log(JSON.stringify(rows.map((row) => row.children[1].children[0].children[0].textContent)));"""
    assert run_node(script) == ["WO-1004", "WO-1002", "WO-1001"]


def test_a_row_shows_the_unit_the_pills_and_the_office_badge() -> None:
    script = f"""{imports("w")}
const container = new FakeNode('div');
w.renderWorkOrders(container, [{order(urgency="emergency", needsOffice=True, needsOfficeReason="No answer", smsStatus="failed", smsReason="Blocked")}], 'open', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    text = str(run_node(script))
    assert "WO-1001" in text
    assert "Unit 4B, Maria Lopez" in text
    assert "Emergency" in text
    assert "Open" in text
    assert "Text failed" in text
    assert "Needs the office" in text
    assert "+1 *** *** 0100" in text


def test_a_row_without_the_flag_has_no_office_badge() -> None:
    script = f"""{imports("w")}
const container = new FakeNode('div');
w.renderWorkOrders(container, [{order()}], 'open', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    assert "Needs the office" not in str(run_node(script))


def test_text_from_a_caller_is_shown_as_text_and_never_becomes_markup() -> None:
    hostile = "<img src=x onerror=alert(1)>"
    script = f"""{imports("w")}
const container = new FakeNode('div');
w.renderWorkOrders(container, [{order(tenantName=hostile, unit=hostile, category=hostile, smsReason=hostile)}], 'open', false, () => {{}});
console.log(JSON.stringify({{ text: container.textContent, tags: [...tags(container)] }}));"""
    result = run_node(script)
    assert isinstance(result, dict)
    assert hostile in result["text"]
    assert "img" not in result["tags"]
    assert "script" not in result["tags"]


def test_an_empty_tab_explains_itself() -> None:
    script = f"""{imports("w")}
const container = new FakeNode('div');
const texts = ['open', 'attention', 'all'].map((tab) => {{ w.renderWorkOrders(container, [], tab, false, () => {{}}); return container.textContent; }});
console.log(JSON.stringify(texts));"""
    texts = run_node(script)
    assert isinstance(texts, list)
    assert texts[0].startswith("No open work orders")
    assert texts[1].startswith("Nothing needs attention")
    assert texts[2].startswith("No work orders yet")


def test_the_details_button_calls_back_with_its_ticket() -> None:
    script = f"""{imports("w")}
const container = new FakeNode('div');
let opened = null;
w.renderWorkOrders(container, [{order()}], 'open', false, (picked) => {{ opened = picked.ticket; }});
const button = container.children[0].children[0].children[2].children[0];
button.listeners.click();
console.log(JSON.stringify({{ opened, label: button.attrs['aria-label'] }}));"""
    assert run_node(script) == {"opened": "WO-1001", "label": "Details for WO-1001, unit 4B"}


def test_the_call_tabs_are_all_transferred_and_needs_attention() -> None:
    calls = [
        {"outcome": "reported", "status": "completed", "endReason": "agent_hung_up"},
        {"outcome": "transferred", "status": "completed", "endReason": "transferred"},
        {"outcome": None, "status": "failed", "endReason": None},
    ]
    script = f"""{imports("c")}
const calls = {json.dumps(calls)};
console.log(JSON.stringify(c.CALL_TABS.map((tab) => [tab.id, tab.label, calls.filter(tab.match).length])));"""
    assert run_node(script) == [
        ["all", "All", 3],
        ["transferred", "Transferred", 1],
        ["attention", "Needs attention", 1],
    ]


def test_an_empty_call_tab_explains_itself() -> None:
    script = f"""{imports("c")}
const container = new FakeNode('div');
c.renderCalls(container, [], 'transferred', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    text = str(run_node(script))
    assert text.startswith("No transferred calls")
    assert "on-call team" in text


def test_ticket_outcomes_have_readable_labels() -> None:
    script = f"""{imports("f")}
console.log(JSON.stringify([f.outcomeLabel('reported'), f.outcomeLabel('checked'), f.outcomeLabel('transferred'),
  f.outcomeLabel(null), f.outcomeTone('reported'), f.outcomeTone('checked'), f.outcomeTone('transferred')]));"""
    assert run_node(script) == [
        "Ticket logged",
        "Request checked",
        "Transferred",
        "No outcome",
        "good",
        "",
        "info",
    ]


def test_a_skipped_text_has_a_readable_label() -> None:
    script = (
        f"{imports('f')}\nconsole.log(JSON.stringify([f.textStatusLabel('skipped'), f.textStatusTone('skipped')]));"
    )
    assert run_node(script) == ["skipped", "info"]


def test_the_work_order_search_has_a_label_and_filters_on_what_the_row_shows() -> None:
    page = (JS.parent / "index.html").read_text()
    assert re.search(r'<label for="work-order-search">[^<]+</label>', page)
    assert 'id="work-order-search" type="search"' in page
    script = (JS / "workorders.js").read_text()
    match = re.search(r"export function workOrderMatchesSearch\(order, query\) \{(.*?)\n\}", script, re.S)
    assert match is not None
    body = match.group(1)
    for field in ("order.ticket", "order.unit", "order.tenantName", "order.category"):
        assert field in body
    assert "phone" not in body.lower()
    assert "No ticket matches" in script
    assert "workOrderQuery" in (JS / "dashboard.js").read_text()
