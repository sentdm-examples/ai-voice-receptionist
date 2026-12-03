import { api, errorMessage } from './api.js';
import { $, h, replace } from './dom.js';
import { agentLabel, agentTone, checkTone } from './format.js';
import { pill } from './parts.js';

const OVERALL = {
  ok: ['Everything is ready.', 'good'],
  warn: ['The assistant works, with warnings.', 'warn'],
  fail: ['The assistant cannot take calls yet.', 'bad'],
};

const CHECK_LABELS = { ok: 'OK', warn: 'Warning', fail: 'Failed', skipped: 'Skipped' };

/**
 * @typedef {{ id: string, label: string, status: string, detail: string, fix: string | null }} Check
 * @typedef {{ status: string, checks: Check[], agent: { state: string, detail: string, since: string | null }, activeCalls: number, checkedAt: string }} Readiness
 */

/** @param {Readiness['agent']} agent */
export function renderAgentPill(agent) {
  const node = $('#agent-pill');
  node.hidden = false;
  node.className = `pill ${agentTone(agent.state) || 'plain'}`;
  node.textContent = agentLabel(agent.state);
  node.title = agent.detail;
}

/**
 * @param {HTMLElement} container
 * @param {Readiness} data
 */
function renderReady(container, data) {
  const [summary, tone] = OVERALL[/** @type {keyof typeof OVERALL} */ (data.status)] ?? [data.status, ''];
  replace(
    container,
    h('div', { class: 'ready-head' }, h('p', {}, pill(data.status === 'ok' ? 'OK' : data.status === 'warn' ? 'Warning' : 'Failed', tone), summary), h('p', { class: 'muted', text: data.agent.detail })),
    h(
      'ul',
      { class: 'ready-list' },
      data.checks.map((check) =>
        h(
          'li',
          {},
          pill(CHECK_LABELS[/** @type {keyof typeof CHECK_LABELS} */ (check.status)] ?? check.status, checkTone(check.status)),
          h('div', {}, h('strong', { text: check.label }), h('p', { class: 'muted', text: check.detail })),
          check.fix ? h('p', { class: 'fix', text: check.fix }) : null,
        ),
      ),
    ),
  );
}

/**
 * Loads readiness into the card and the topbar pill.
 * @param {boolean} refresh
 */
export async function loadReadiness(refresh) {
  const container = $('#readiness-body');
  try {
    /** @type {Readiness} */
    const data = await api(`/api/admin/readiness${refresh ? '?refresh=true' : ''}`);
    renderReady(container, data);
    renderAgentPill(data.agent);
  } catch (error) {
    replace(container, h('p', { class: 'alert-error', role: 'alert', text: `Readiness could not be loaded. ${errorMessage(error)}` }));
  }
}
