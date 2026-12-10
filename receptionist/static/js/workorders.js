import { avatar } from './avatar.js';
import { h, replace } from './dom.js';
import { formatDateTime, textStatusLabel, textStatusTone } from './format.js';
import { emptyState, pill } from './parts.js';

/**
 * @typedef {{ ticket: string, tenantName: string, unit: string, category: string, urgency: string, action: string, status: string, open: boolean, phone: string, callbackPhone: string, needsOffice: boolean, needsOfficeReason: string | null, smsStatus: string, smsReason: string | null, smsChannel: string | null, callId: string | null, revision: number, createdAt: string, updatedAt: string }} WorkOrder
 */

export const URGENCY_LABEL = { emergency: 'Emergency', urgent: 'Urgent', routine: 'Routine' };
export const STATUS_LABEL = { open: 'Open', in_progress: 'In progress', scheduled: 'Scheduled', resolved: 'Resolved', cancelled: 'Cancelled' };
export const STATUSES = ['open', 'in_progress', 'scheduled', 'resolved', 'cancelled'];

const TEXT_PROBLEMS = new Set(['failed', 'blocked', 'filtered']);
const RESEND_STATUSES = new Set(['failed', 'blocked', 'filtered', 'cancelled', 'pending']);

/**
 * @param {string} urgency
 * @returns {string}
 */
export function urgencyLabel(urgency) {
  return URGENCY_LABEL[/** @type {keyof typeof URGENCY_LABEL} */ (urgency)] ?? urgency;
}

/**
 * @param {string} status
 * @returns {string}
 */
export function statusLabel(status) {
  return STATUS_LABEL[/** @type {keyof typeof STATUS_LABEL} */ (status)] ?? status.replaceAll('_', ' ');
}

/**
 * @param {string} urgency
 * @returns {'bad' | 'warn' | ''}
 */
export function urgencyTone(urgency) {
  if (urgency === 'emergency') return 'bad';
  if (urgency === 'urgent') return 'warn';
  return '';
}

/**
 * @param {string} status
 * @returns {'good' | 'info' | ''}
 */
export function workOrderStatusTone(status) {
  if (status === 'resolved') return 'good';
  if (status === 'in_progress' || status === 'scheduled') return 'info';
  return '';
}

/**
 * An open ticket that the office has to look at: flagged by the app, or with a text that did not go out.
 * @param {{ open: boolean, needsOffice: boolean, smsStatus: string }} order
 * @returns {boolean}
 */
export function workOrderNeedsAttention(order) {
  return order.open && (order.needsOffice || TEXT_PROBLEMS.has(order.smsStatus));
}

/**
 * @param {{ smsStatus: string }} order
 * @returns {boolean}
 */
export function canResendWorkOrderText(order) {
  return RESEND_STATUSES.has(order.smsStatus);
}

export const WORK_ORDER_TABS = [
  { id: 'open', label: 'Open', match: (/** @type {WorkOrder} */ order) => order.open },
  { id: 'attention', label: 'Needs attention', match: workOrderNeedsAttention },
  { id: 'all', label: 'All', match: () => true },
];

/**
 * Whether a ticket matches the text typed in the search field. Only what the row shows is searched:
 * ticket, unit, tenant name and category, ignoring case. The phone number is not searched.
 * @param {{ ticket: string, unit: string, tenantName: string, category: string }} order
 * @param {string} query
 * @returns {boolean}
 */
export function workOrderMatchesSearch(order, query) {
  const needle = query.trim().toLowerCase();
  if (needle === '') return true;
  return [order.ticket, order.unit, order.tenantName, order.category].some((field) => field.toLowerCase().includes(needle));
}

const EMPTY = {
  open: ['No open work orders', 'Work orders the assistant logs on a call appear here, emergencies first.'],
  attention: ['Nothing needs attention', 'Every open ticket has a text that went out and nothing is flagged for the office.'],
  all: ['No work orders yet', 'Work orders appear here after the assistant logs one.'],
};

/**
 * @param {WorkOrder} order
 * @param {number} index
 * @param {boolean} animate
 * @param {(order: WorkOrder) => void} onDetails
 */
function renderRow(order, index, animate, onDetails) {
  return h(
    'li',
    { class: `row ${animate ? 'appear' : ''} ${workOrderNeedsAttention(order) ? 'attention' : ''}`.trim(), '--n': index },
    avatar(order.tenantName),
    h(
      'div',
      { class: 'who' },
      h('div', {}, h('strong', { text: order.ticket }), h('span', { class: 'muted', text: ` ${order.category}` })),
      h('span', { text: `Unit ${order.unit}, ${order.tenantName}` }),
      h(
        'div',
        { class: 'meta' },
        pill(urgencyLabel(order.urgency), urgencyTone(order.urgency)),
        pill(statusLabel(order.status), workOrderStatusTone(order.status)),
        pill(`Text ${textStatusLabel(order.smsStatus).toLowerCase()}`, textStatusTone(order.smsStatus), order.smsReason ?? undefined),
        order.needsOffice ? pill('Needs the office', 'warn', order.needsOfficeReason ?? undefined) : null,
        h('span', { text: formatDateTime(order.createdAt) }),
        h('span', { class: 'phone-no mono', text: order.phone }),
      ),
    ),
    h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-label': `Details for ${order.ticket}, unit ${order.unit}`, onclick: () => onDetails(order) }, 'Details')),
  );
}

/**
 * The server sends the list with emergencies first, then urgent, then routine, and the newest first in each group.
 * @param {HTMLElement} container
 * @param {WorkOrder[]} orders
 * @param {string} tab
 * @param {boolean} animate
 * @param {(order: WorkOrder) => void} onDetails
 * @param {string} [query] text typed in the search field; empty shows every ticket of the tab
 */
export function renderWorkOrders(container, orders, tab, animate, onDetails, query = '') {
  const active = WORK_ORDER_TABS.find((entry) => entry.id === tab) ?? WORK_ORDER_TABS[0];
  const shown = orders.filter(active.match).filter((order) => workOrderMatchesSearch(order, query));
  if (shown.length === 0) {
    if (query.trim() !== '') {
      replace(container, emptyState('No ticket matches', 'Try a ticket number, a unit, a tenant name or a category.'));
      return;
    }
    const [title, text] = EMPTY[/** @type {keyof typeof EMPTY} */ (active.id)];
    replace(container, emptyState(title, text));
    return;
  }
  replace(container, h('ul', { class: 'list' }, shown.map((order, index) => renderRow(order, index, animate, onDetails))));
}
