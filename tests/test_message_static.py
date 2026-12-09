"""Checks on the Messages part of the admin page that need no browser: static checks on the files, and node runs
against a small stand-in DOM, the way the work order checks do."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from receptionist.api import admin
from receptionist.office_messages import STATUSES, TOPICS

from .test_maintenance_static import DOM, run_node

STATIC = Path(__file__).resolve().parent.parent / "receptionist" / "static"
JS = STATIC / "js"
NEW_SCRIPTS = ("messages.js", "message-details.js")
PAGE_IDS = (
    "messages",
    "message-tabs",
    "message-dialog",
    "message-title",
    "message-body",
    "message-close",
    "messages-title",
    "stat-messages",
    "stat-messages-card",
)

MODULES = {"m": "messages", "f": "format", "d": "message-details", "c": "call-details"}


def imports(*names: str) -> str:
    return "\n".join(f"import * as {name} from {json.dumps((JS / f'{MODULES[name]}.js').as_uri())};" for name in names)


def message(**fields: object) -> str:
    base = {
        "reference": "MSG-2001",
        "callerName": "Maria Lopez",
        "topic": "rent",
        "status": "open",
        "open": True,
        "phone": "+1 *** *** 0100",
        "callbackPhone": "None given",
        "callId": "call_1",
        "createdAt": "2026-12-02T15:00:00Z",
        "updatedAt": "2026-12-02T15:00:00Z",
    }
    return json.dumps({**base, **fields})


def detail(**fields: object) -> str:
    base = json.loads(message())
    extra = {
        "body": "I have a question about my rent for December.",
        "phoneFull": "+14155550100",
        "callbackPhoneFull": "",
    }
    return json.dumps({**base, **extra, **fields})


# A DOM with enough of a dialog for the details module, and a fetch that answers from a table.
DIALOG = """
globalThis.window = { location: { assign() {}, replace() {} }, setTimeout, clearTimeout };
const nodes = {};
const dialog = () => { const node = new FakeNode('dialog'); node.open = false; node.showModal = () => { node.open = true; };
  node.close = () => { node.open = false; }; return node; };
document.querySelector = (selector) => (nodes[selector] ??= selector.endsWith('dialog') ? dialog() : new FakeNode('div'));
const calls = [];
globalThis.fetch = async (path, options = {}) => {
  calls.push({ path, method: options.method ?? 'GET', body: options.body ?? null });
  const answer = globalThis.answers[`${options.method ?? 'GET'} ${path}`];
  if (!answer) return { ok: false, status: 404, json: async () => ({ error: 'Not found.', code: 'not_found' }) };
  return { ok: true, status: 200, json: async () => answer() };
};
const find = (node, predicate, found = []) => {
  if ('text' in node) return found;
  if (predicate(node)) found.push(node);
  node.children.forEach((kid) => find(kid, predicate, found));
  return found;
};
"""


def test_the_new_scripts_exist() -> None:
    for name in NEW_SCRIPTS:
        assert (JS / name).is_file(), name


def test_the_page_has_the_messages_section_after_the_work_orders_and_its_ids() -> None:
    page = (STATIC / "index.html").read_text()
    ids = set(re.findall(r'id="([^"]+)"', page))
    for name in PAGE_IDS:
        assert name in ids, name
    assert page.index('id="work-orders-title"') < page.index('id="messages-title"')
    assert page.index('id="messages-title"') < page.index('id="call-dialog"')
    assert '<h2 id="messages-title">Messages</h2>' in page


def test_the_page_has_an_open_messages_card_and_keeps_the_other_cards_in_place() -> None:
    page = (STATIC / "index.html").read_text()
    cards = re.findall(r"<small>([^<]+)</small>", page)
    assert cards == [
        "Calls today",
        "Active calls",
        "Open work orders",
        "Emergencies open",
        "Need the office",
        "Texts need attention",
        "Open messages",
    ]


def test_the_message_tabs_and_dialog_have_accessible_names() -> None:
    page = (STATIC / "index.html").read_text()
    assert 'aria-label="Filter messages"' in page
    assert 'aria-labelledby="message-title"' in page
    assert 'aria-labelledby="messages-title"' in page
    assert 'id="message-close">Close</button>' in page


def test_the_page_still_has_no_inline_style_or_script() -> None:
    page = (STATIC / "index.html").read_text()
    assert re.search(r"\sstyle\s*=", page) is None
    assert re.search(r"<script(?![^>]*\ssrc=)", page) is None
    assert re.search(r"\son\w+\s*=", page) is None


@pytest.mark.parametrize("name", NEW_SCRIPTS)
def test_the_new_scripts_write_no_inline_style_markup_or_html(name: str) -> None:
    text = (JS / name).read_text()
    assert re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", text) is None
    assert re.search(r"setAttribute\(\s*['\"]style|\bstyle\s*:|\.cssText|\.style\.", text) is None
    assert "eval(" not in text
    assert "new Function" not in text


@pytest.mark.parametrize("name", NEW_SCRIPTS)
def test_the_new_scripts_have_no_external_address_and_no_removed_product_words(name: str) -> None:
    text = (JS / name).read_text()
    assert re.search(r"https?://", text) is None
    assert re.search(r"appointment|dental|reschedul|booking", text, re.IGNORECASE) is None


def test_the_dashboard_reads_the_message_routes_and_shows_the_card() -> None:
    dashboard = (JS / "dashboard.js").read_text()
    assert "'/api/admin/messages'" in dashboard
    assert "setStat('messages', summary.openMessages" in dashboard
    assert "initMessageDetails" in dashboard
    assert "renderMessages" in dashboard
    assert "drawMessageTabs()" in dashboard


def test_the_message_scripts_only_call_routes_that_exist() -> None:
    routes = {route.path for route in admin.routes}  # type: ignore[attr-defined]
    used: set[str] = set()
    for name in ("dashboard.js", "message-details.js"):
        for found in re.findall(r"['`](/api/admin/messages[^'`]*)['`]", (JS / name).read_text()):
            used.add(re.sub(r"\$\{[^}]*\}", "{reference}", found))
    assert used == {
        "/api/admin/messages",
        "/api/admin/messages/{reference}",
        "/api/admin/messages/{reference}/status",
    }
    assert used <= routes


def test_the_status_button_names_itself_and_the_close_button_is_wired() -> None:
    text = (JS / "message-details.js").read_text()
    assert "'Mark handled'" in text
    assert "'Reopen'" in text
    assert "$('#message-close')" in text
    assert "closeOnBackdrop(dialog)" in text


def test_the_statuses_match_the_server() -> None:
    assert run_node(f"{imports('m')}\nconsole.log(JSON.stringify(m.MESSAGE_STATUSES));") == list(STATUSES)


def test_the_topics_match_the_server() -> None:
    assert run_node(f"{imports('m')}\nconsole.log(JSON.stringify(Object.keys(m.TOPIC_LABEL)));") == list(TOPICS)


def test_the_tabs_are_open_handled_and_all() -> None:
    script = f"{imports('m')}\nconsole.log(JSON.stringify(m.MESSAGE_TABS.map((tab) => [tab.id, tab.label])));"
    assert run_node(script) == [["open", "Open"], ["handled", "Handled"], ["all", "All"]]


def test_the_tabs_split_open_and_handled_messages() -> None:
    items = [
        message(reference="MSG-2001"),
        message(reference="MSG-2002", status="handled", open=False),
        message(reference="MSG-2003"),
    ]
    script = f"""{imports("m")}
const all = [{",".join(items)}];
const pick = (id) => m.MESSAGE_TABS.find((tab) => tab.id === id).match;
console.log(JSON.stringify(Object.fromEntries(['open', 'handled', 'all'].map((id) => [id, all.filter(pick(id)).map((x) => x.reference)]))));"""
    assert run_node(script) == {
        "open": ["MSG-2001", "MSG-2003"],
        "handled": ["MSG-2002"],
        "all": ["MSG-2001", "MSG-2002", "MSG-2003"],
    }


def test_labels_and_tones() -> None:
    script = f"""{imports("m")}
console.log(JSON.stringify([
  m.topicLabel('leasing'), m.topicLabel('rent'), m.topicLabel('complaint'), m.topicLabel('other'), m.topicLabel('new_topic'),
  m.messageStatusLabel('open'), m.messageStatusLabel('handled'), m.messageStatusLabel('on_hold'),
  m.messageStatusTone('open'), m.messageStatusTone('handled'),
]));"""
    assert run_node(script) == [
        "Leasing",
        "Rent",
        "Complaint",
        "Other",
        "new topic",
        "Open",
        "Handled",
        "on hold",
        "warn",
        "good",
    ]


def test_the_outcome_of_a_call_that_left_a_message_has_a_label_and_a_tone() -> None:
    script = (
        f"{imports('f')}\nconsole.log(JSON.stringify([f.outcomeLabel('message_left'), f.outcomeTone('message_left')]));"
    )
    assert run_node(script) == ["Message left", "good"]


def test_the_other_outcomes_keep_their_labels_and_tones() -> None:
    script = f"""{imports("f")}
console.log(JSON.stringify([f.outcomeLabel('reported'), f.outcomeLabel('checked'), f.outcomeLabel('transferred'),
  f.outcomeTone('reported'), f.outcomeTone('checked'), f.outcomeTone('transferred')]));"""
    assert run_node(script) == ["Ticket logged", "Request checked", "Transferred", "good", "", "info"]


def test_the_list_keeps_the_order_of_the_server() -> None:
    items = [message(reference="MSG-2004"), message(reference="MSG-2002"), message(reference="MSG-2001")]
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{",".join(items)}], 'open', false, () => {{}});
const rows = container.children[0].children;
console.log(JSON.stringify(rows.map((row) => row.children[1].children[0].children[0].textContent)));"""
    assert run_node(script) == ["MSG-2004", "MSG-2002", "MSG-2001"]


def test_a_row_shows_reference_topic_name_masked_number_time_and_status() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{message(topic="complaint", callerName="Owen Park")}], 'open', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    text = str(run_node(script))
    assert "MSG-2001" in text
    assert "Complaint" in text
    assert "Owen Park" in text
    assert "+1 *** *** 0100" in text
    assert "Dec 2" in text
    assert "Open" in text


def test_a_row_never_shows_the_text_of_the_message_or_a_full_number() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{detail(body="A private matter", phoneFull="+14155550100")}], 'all', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    text = str(run_node(script))
    assert "private matter" not in text
    assert "+14155550100" not in text


def test_text_from_a_caller_is_shown_as_text_and_never_becomes_markup() -> None:
    hostile = "<img src=x onerror=alert(1)>"
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{message(callerName=hostile, topic=hostile, phone=hostile)}], 'all', false, () => {{}});
console.log(JSON.stringify({{ text: container.textContent, tags: [...tags(container)] }}));"""
    result = run_node(script)
    assert isinstance(result, dict)
    assert hostile in result["text"]
    assert "img" not in result["tags"]
    assert "script" not in result["tags"]


def test_a_row_has_no_inline_style_attribute() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{message()}], 'open', true, () => {{}});
const seen = [];
const walk = (node) => {{ if ('text' in node) return; seen.push(Object.keys(node.attrs)); node.children.forEach(walk); }};
walk(container);
console.log(JSON.stringify(seen.flat()));"""
    result = run_node(script)
    assert isinstance(result, list)
    assert "style" not in result


def test_the_details_button_names_the_message_and_calls_back_with_it() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
let opened = null;
m.renderMessages(container, [{message()}], 'open', false, (picked) => {{ opened = picked.reference; }});
const button = container.children[0].children[0].children[2].children[0];
button.listeners.click();
console.log(JSON.stringify({{ opened, label: button.attrs['aria-label'], type: button.attrs.type }}));"""
    assert run_node(script) == {
        "opened": "MSG-2001",
        "label": "Details for MSG-2001, rent, from Maria Lopez",
        "type": "button",
    }


def test_an_empty_tab_explains_itself() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
const texts = ['open', 'handled', 'all', 'unknown'].map((tab) => {{ m.renderMessages(container, [], tab, false, () => {{}}); return container.textContent; }});
console.log(JSON.stringify(texts));"""
    texts = run_node(script)
    assert isinstance(texts, list)
    assert texts[0].startswith("No open messages")
    assert texts[1].startswith("No handled messages")
    assert texts[2].startswith("No messages yet")
    assert texts[3].startswith("No open messages")


def test_a_tab_with_only_other_messages_is_empty() -> None:
    script = f"""{imports("m")}
const container = new FakeNode('div');
m.renderMessages(container, [{message(status="handled", open=False)}], 'open', false, () => {{}});
console.log(JSON.stringify(container.textContent));"""
    assert str(run_node(script)).startswith("No open messages")


def test_the_details_dialog_shows_the_full_text_the_callback_number_and_a_mark_handled_button() -> None:
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/messages/MSG-2001': () => ({detail(callbackPhoneFull="+14155550111")}) }};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
const body = nodes['#message-body'];
const buttons = find(body, (node) => node.tag === 'button').map((node) => node.attrs['aria-label'] ?? node.textContent);
console.log(JSON.stringify({{ text: body.textContent, title: nodes['#message-title'].textContent, buttons, opened: nodes['#message-dialog'].open }}));"""
    result = run_node(script)
    assert isinstance(result, dict)
    assert "I have a question about my rent for December." in result["text"]
    assert "+14155550111" in result["text"]
    assert "+14155550100" in result["text"]
    assert result["title"] == "MSG-2001, rent"
    assert result["buttons"] == ["Open the call", "Mark handled"]
    assert result["opened"] is True


def test_the_details_dialog_says_when_no_callback_number_was_given_and_the_number_is_hidden() -> None:
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/messages/MSG-2001': () => ({detail(phoneFull="")}) }};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
console.log(JSON.stringify(nodes['#message-body'].textContent));"""
    text = str(run_node(script))
    assert "None given" in text
    assert "Hidden number" in text
    assert "no text" in text


def test_the_details_dialog_shows_the_text_as_text_and_never_as_markup() -> None:
    hostile = "<script>alert(1)</script><img src=x onerror=alert(1)>"
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/messages/MSG-2001': () => ({detail(body=hostile, callerName=hostile)}) }};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'x' }});
const body = nodes['#message-body'];
console.log(JSON.stringify({{ text: body.textContent, tags: [...tags(body)] }}));"""
    result = run_node(script)
    assert isinstance(result, dict)
    assert hostile in result["text"]
    assert "script" not in result["tags"]
    assert "img" not in result["tags"]


def test_marking_a_message_handled_posts_the_status_and_offers_to_reopen_it() -> None:
    script = f"""{imports("d")}
{DIALOG}
let current = {detail()};
globalThis.answers = {{
  'GET /api/admin/messages/MSG-2001': () => current,
  'POST /api/admin/messages/MSG-2001/status': () => {{ current = {{ ...current, status: 'handled', open: false }}; return current; }},
}};
let changes = 0;
const open = d.initMessageDetails({{ onChange() {{ changes += 1; }}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
const body = nodes['#message-body'];
const handle = find(body, (node) => node.tag === 'button' && node.attrs['aria-label'] === 'Mark handled')[0];
await handle.listeners.click();
const labels = find(body, (node) => node.tag === 'button').map((node) => node.attrs['aria-label'] ?? node.textContent);
console.log(JSON.stringify({{ post: calls.find((c) => c.method === 'POST'), changes, labels, text: body.textContent }}));"""
    result = run_node(script)
    assert isinstance(result, dict)
    assert result["post"] == {
        "path": "/api/admin/messages/MSG-2001/status",
        "method": "POST",
        "body": '{"status":"handled"}',
    }
    assert result["changes"] == 1
    assert result["labels"] == ["Open the call", "Reopen"]
    assert "Handled" in result["text"]


def test_reopening_a_handled_message_posts_open() -> None:
    script = f"""{imports("d")}
{DIALOG}
let current = {detail(status="handled", open=False)};
globalThis.answers = {{
  'GET /api/admin/messages/MSG-2001': () => current,
  'POST /api/admin/messages/MSG-2001/status': () => {{ current = {{ ...current, status: 'open', open: true }}; return current; }},
}};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
const body = nodes['#message-body'];
const reopen = find(body, (node) => node.tag === 'button' && node.attrs['aria-label'] === 'Reopen')[0];
await reopen.listeners.click();
console.log(JSON.stringify(calls.find((c) => c.method === 'POST').body));"""
    assert run_node(script) == '{"status":"open"}'


def test_the_details_dialog_says_so_when_the_message_cannot_be_loaded() -> None:
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{}};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2009', callerName: 'x' }});
const body = nodes['#message-body'];
const alert = find(body, (node) => node.attrs.role === 'alert');
console.log(JSON.stringify({{ text: body.textContent, alerts: alert.length }}));"""
    assert run_node(script) == {"text": "Not found.", "alerts": 1}


def test_the_details_dialog_opens_the_call_of_the_message() -> None:
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/messages/MSG-2001': () => ({detail()}) }};
let called = null;
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall(id) {{ called = id; }} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
const button = find(nodes['#message-body'], (node) => node.tag === 'button' && node.textContent === 'Open the call')[0];
button.listeners.click();
console.log(JSON.stringify(called));"""
    assert run_node(script) == "call_1"


def test_a_message_that_was_not_left_on_a_call_has_no_call_button() -> None:
    script = f"""{imports("d")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/messages/MSG-2001': () => ({detail(callId=None)}) }};
const open = d.initMessageDetails({{ onChange() {{}}, onOpenCall() {{}} }});
await open({{ reference: 'MSG-2001', callerName: 'Maria Lopez' }});
console.log(JSON.stringify(nodes['#message-body'].textContent));"""
    assert "not left on a call" in str(run_node(script))


def test_the_call_dialog_lists_the_messages_left_on_the_call() -> None:
    call: dict[str, object] = {
        "id": "call_1",
        "caller": "+1 *** *** 0100",
        "callerFull": "+14155550100",
        "number": "+14155550123",
        "status": "completed",
        "outcome": "message_left",
        "endReason": "agent_hung_up",
        "failureReason": None,
        "durationSeconds": 60,
        "startedAt": "2026-12-02T15:00:00Z",
        "transcript": [],
        "events": [],
        "workOrders": [],
        "messages": [json.loads(detail())],
    }
    script = f"""{imports("c")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/calls/call_1': () => ({json.dumps(call)}) }};
const open = c.initCallDetails();
await open({{ id: 'call_1', caller: '' }});
console.log(JSON.stringify(nodes['#call-body'].textContent));"""
    text = str(run_node(script))
    assert "Messages left on this call" in text
    assert "MSG-2001" in text
    assert "I have a question about my rent for December." in text
    assert "Message left" in text


def test_the_call_dialog_says_when_a_call_left_no_message() -> None:
    call: dict[str, object] = {
        "id": "call_1",
        "caller": "+1 *** *** 0100",
        "callerFull": None,
        "number": None,
        "status": "completed",
        "outcome": None,
        "endReason": None,
        "failureReason": None,
        "durationSeconds": None,
        "startedAt": "2026-12-02T15:00:00Z",
        "transcript": [],
        "events": [],
        "workOrders": [],
        "messages": [],
    }
    script = f"""{imports("c")}
{DIALOG}
globalThis.answers = {{ 'GET /api/admin/calls/call_1': () => ({json.dumps(call)}) }};
const open = c.initCallDetails();
await open({{ id: 'call_1', caller: '' }});
console.log(JSON.stringify(nodes['#call-body'].textContent));"""
    assert "This call did not leave a message." in str(run_node(script))


def test_the_dom_stand_in_is_the_one_of_the_work_order_checks() -> None:
    assert "class FakeNode" in DOM
