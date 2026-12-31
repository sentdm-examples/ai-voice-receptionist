import { api, errorMessage } from './api.js';
import { $, h, toast } from './dom.js';
import { initCallDetails } from './call-details.js';
import { CALL_TABS, renderCalls } from './calls.js';
import { setTimeZone } from './format.js';
import { initMessageDetails } from './message-details.js';
import { MESSAGE_TABS, renderMessages } from './messages.js';
import { loadReadiness } from './readiness.js';
import { initWebCall } from './webcall.js';
import { initWorkOrderDetails } from './workorder-details.js';
import { WORK_ORDER_TABS, renderWorkOrders } from './workorders.js';

const REFRESH_MS = 4000;

/** @typedef {{ callsToday: number, activeCalls: number, openWorkOrders: number, openMessages: number, emergenciesOpen: number, needsOffice: number, textsFailed: number }} Summary */

/** @type {import('./calls.js').Call[]} */
let calls = [];
/** @type {import('./workorders.js').WorkOrder[]} */
let workOrders = [];
/** @type {import('./messages.js').OfficeMessage[]} */
let messages = [];
let callTab = 'all';
let workOrderTab = 'open';
let workOrderQuery = '';
let messageTab = 'open';
let signature = '';
let animateCalls = true;
let animateWorkOrders = true;
let animateMessages = true;

const callList = $('#calls');
const workOrderList = $('#work-orders');
const messageList = $('#messages');
/** @type {(call: { id: string, caller: string }) => Promise<void>} */
let openCall = async () => {};
/** @type {(order: { ticket: string, tenantName: string }) => Promise<void>} */
let openWorkOrder = async () => {};
/** @type {(message: { reference: string, callerName: string }) => Promise<void>} */
let openMessage = async () => {};

/**
 * @param {string} id
 * @param {number} value
 * @param {boolean} hot
 */
function setStat(id, value, hot) {
  $(`#stat-${id}`).textContent = String(value);
  const card = document.getElementById(`stat-${id}-card`);
  if (card) card.classList.toggle('hot', hot);
}

/** @param {Summary} summary */
function renderSummary(summary) {
  setStat('calls', summary.callsToday, false);
  setStat('active', summary.activeCalls, false);
  setStat('open', summary.openWorkOrders, false);
  setStat('emergencies', summary.emergenciesOpen, summary.emergenciesOpen > 0);
  setStat('office', summary.needsOffice, summary.needsOffice > 0);
  setStat('failed', summary.textsFailed, summary.textsFailed > 0);
  setStat('messages', summary.openMessages, summary.openMessages > 0);
}

function renderCallList() {
  renderCalls(callList, calls, callTab, animateCalls, openCall);
  animateCalls = false;
}

function renderWorkOrderList() {
  renderWorkOrders(workOrderList, workOrders, workOrderTab, animateWorkOrders, openWorkOrder, workOrderQuery);
  animateWorkOrders = false;
}

function renderMessageList() {
  renderMessages(messageList, messages, messageTab, animateMessages, openMessage);
  animateMessages = false;
}

/**
 * @param {HTMLElement} node
 * @param {{ id: string, label: string }[]} tabs
 * @param {() => string} current
 * @param {(id: string) => void} select
 */
function renderTabs(node, tabs, current, select) {
  const hadFocus = node.contains(document.activeElement);
  node.textContent = '';
  for (const entry of tabs) {
    const on = entry.id === current();
    node.append(h('button', { type: 'button', 'aria-pressed': String(on), class: on ? 'on' : '', text: entry.label, onclick: () => select(entry.id) }));
  }
  if (hadFocus) /** @type {HTMLElement} */ (node.querySelector('.on')).focus();
}

function drawCallTabs() {
  renderTabs($('#call-tabs'), CALL_TABS, () => callTab, (id) => {
    callTab = id;
    animateCalls = true;
    drawCallTabs();
    renderCallList();
  });
}

function drawWorkOrderTabs() {
  renderTabs($('#work-order-tabs'), WORK_ORDER_TABS, () => workOrderTab, (id) => {
    workOrderTab = id;
    animateWorkOrders = true;
    drawWorkOrderTabs();
    renderWorkOrderList();
  });
}

function wireWorkOrderSearch() {
  const field = /** @type {HTMLInputElement} */ ($('#work-order-search'));
  field.addEventListener('input', () => {
    workOrderQuery = field.value;
    renderWorkOrderList();
  });
}

function drawMessageTabs() {
  renderTabs($('#message-tabs'), MESSAGE_TABS, () => messageTab, (id) => {
    messageTab = id;
    animateMessages = true;
    drawMessageTabs();
    renderMessageList();
  });
}

async function refresh() {
  try {
    const [summary, nextCalls, nextWorkOrders, nextMessages] = await Promise.all([api('/api/admin/summary'), api('/api/admin/calls'), api('/api/admin/work-orders'), api('/api/admin/messages')]);
    const next = JSON.stringify([summary, nextCalls, nextWorkOrders, nextMessages]);
    if (next === signature) return;
    const first = signature === '';
    const callsChanged = first || JSON.stringify(nextCalls) !== JSON.stringify(calls);
    const workOrdersChanged = first || JSON.stringify(nextWorkOrders) !== JSON.stringify(workOrders);
    const messagesChanged = first || JSON.stringify(nextMessages) !== JSON.stringify(messages);
    signature = next;
    calls = nextCalls;
    workOrders = nextWorkOrders;
    messages = nextMessages;
    renderSummary(summary);
    if (callsChanged) renderCallList();
    if (workOrdersChanged) renderWorkOrderList();
    if (messagesChanged) renderMessageList();
  } catch (error) {
    if (signature === '') {
      for (const node of [callList, workOrderList, messageList]) node.replaceChildren(h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  }
}

function shouldPoll() {
  return document.visibilityState === 'visible' && !document.querySelector('dialog[open]');
}

async function start() {
  const session = await api('/api/admin/session').catch(() => ({ required: false, signedIn: true }));
  if (session.required && !session.signedIn) {
    window.location.replace('/login');
    return;
  }
  const config = await api('/api/config');
  setTimeZone(config.timezone);
  $('#business').textContent = config.businessName;
  document.title = `${config.businessName} maintenance line`;
  const environment = $('#mode');
  environment.textContent = config.sandbox ? 'Sandbox' : 'Live';
  environment.className = `mode ${config.sandbox ? 'sandbox' : 'live'}`;
  environment.title = config.sandbox ? 'Sandbox mode. Nothing is delivered to a phone.' : 'Live mode. Texts are delivered to real phones.';

  if (session.required) {
    const signOut = $('#signout');
    signOut.hidden = false;
    signOut.addEventListener('click', async () => {
      try {
        await api('/api/admin/logout', { method: 'POST' });
        window.location.assign('/login');
      } catch (error) {
        toast(errorMessage(error));
      }
    });
  }

  /** @type {HTMLAnchorElement} */ ($('#work-orders-csv')).href = '/api/admin/work-orders.csv';

  openCall = initCallDetails();
  openWorkOrder = initWorkOrderDetails({
    onChange: refresh,
    onOpenCall: (/** @type {string} */ id) => {
      /** @type {HTMLDialogElement} */ ($('#work-order-dialog')).close();
      openCall({ id, caller: '' });
    },
  });
  openMessage = initMessageDetails({
    onChange: refresh,
    onOpenCall: (/** @type {string} */ id) => {
      /** @type {HTMLDialogElement} */ ($('#message-dialog')).close();
      openCall({ id, caller: '' });
    },
  });

  const recheck = /** @type {HTMLButtonElement} */ ($('#recheck'));
  recheck.addEventListener('click', async () => {
    recheck.disabled = true;
    await loadReadiness(true);
    recheck.disabled = false;
  });

  drawCallTabs();
  drawWorkOrderTabs();
  wireWorkOrderSearch();
  drawMessageTabs();
  loadReadiness(false);
  initWebCall();
  await refresh();

  window.setInterval(() => {
    if (shouldPoll()) refresh();
  }, REFRESH_MS);
  document.addEventListener('visibilitychange', () => {
    if (shouldPoll()) refresh();
  });
}

start().catch((error) => {
  for (const node of [callList, workOrderList, messageList]) node.replaceChildren(h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
});
