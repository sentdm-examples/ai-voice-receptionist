import { api, errorMessage } from './api.js';
import { $, h, toast } from './dom.js';
import { initAppointmentDetails } from './appointment-details.js';
import { APPOINTMENT_TABS, renderAppointments } from './appointments.js';
import { initCallDetails } from './call-details.js';
import { CALL_TABS, renderCalls } from './calls.js';
import { setTimeZone } from './format.js';
import { loadReadiness } from './readiness.js';
import { initWebCall } from './webcall.js';

const REFRESH_MS = 4000;

/** @type {import('./calls.js').Call[]} */
let calls = [];
/** @type {import('./appointments.js').Appointment[]} */
let appointments = [];
let callTab = 'all';
let appointmentTab = 'upcoming';
let signature = '';
let animateCalls = true;
let animateAppointments = true;

const callList = $('#calls');
const appointmentList = $('#appointments');
/** @type {(call: { id: string, caller: string }) => Promise<void>} */
let openCall = async () => {};
/** @type {(appointment: { id: string, customerName: string }) => Promise<void>} */
let openAppointment = async () => {};

/** @param {{ callsToday: number, activeCalls: number, upcomingAppointments: number, textsFailed: number }} summary */
function renderSummary(summary) {
  $('#stat-calls').textContent = String(summary.callsToday);
  $('#stat-active').textContent = String(summary.activeCalls);
  $('#stat-upcoming').textContent = String(summary.upcomingAppointments);
  $('#stat-failed').textContent = String(summary.textsFailed);
  $('#stat-failed-card').classList.toggle('hot', summary.textsFailed > 0);
}

function renderCallList() {
  renderCalls(callList, calls, callTab, animateCalls, openCall);
  animateCalls = false;
}

function renderAppointmentList() {
  renderAppointments(appointmentList, appointments, appointmentTab, animateAppointments, openAppointment);
  animateAppointments = false;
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

function drawAppointmentTabs() {
  renderTabs($('#appointment-tabs'), APPOINTMENT_TABS, () => appointmentTab, (id) => {
    appointmentTab = id;
    animateAppointments = true;
    drawAppointmentTabs();
    renderAppointmentList();
  });
}

async function refresh() {
  try {
    const [summary, nextCalls, nextAppointments] = await Promise.all([api('/api/admin/summary'), api('/api/admin/calls'), api('/api/admin/appointments')]);
    const next = JSON.stringify([summary, nextCalls, nextAppointments]);
    if (next === signature) return;
    const first = signature === '';
    const callsChanged = first || JSON.stringify(nextCalls) !== JSON.stringify(calls);
    const appointmentsChanged = first || JSON.stringify(nextAppointments) !== JSON.stringify(appointments);
    signature = next;
    calls = nextCalls;
    appointments = nextAppointments;
    renderSummary(summary);
    if (callsChanged) renderCallList();
    if (appointmentsChanged) renderAppointmentList();
  } catch (error) {
    if (signature === '') {
      for (const node of [callList, appointmentList]) node.replaceChildren(h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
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
  document.title = `${config.businessName} receptionist`;
  const mode = $('#mode');
  mode.textContent = config.sandbox ? 'Sandbox' : 'Live';
  mode.className = `mode ${config.sandbox ? 'sandbox' : 'live'}`;
  mode.title = config.sandbox ? 'Sandbox mode. Nothing is delivered to a phone.' : 'Live mode. Texts are delivered to real phones.';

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

  openCall = initCallDetails();
  openAppointment = initAppointmentDetails({
    onChange: refresh,
    onOpenCall: (id) => {
      /** @type {HTMLDialogElement} */ ($('#appointment-dialog')).close();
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
  drawAppointmentTabs();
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
  for (const node of [callList, appointmentList]) node.replaceChildren(h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
});
