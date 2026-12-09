import { avatar } from './avatar.js';
import { h, replace } from './dom.js';
import { formatDateTime } from './format.js';
import { emptyState, pill } from './parts.js';

/**
 * @typedef {{ reference: string, callerName: string, topic: string, status: string, open: boolean, phone: string, callbackPhone: string, callId: string | null, createdAt: string, updatedAt: string }} OfficeMessage
 */

export const TOPIC_LABEL = { leasing: 'Leasing', rent: 'Rent', complaint: 'Complaint', other: 'Other' };
export const MESSAGE_STATUS_LABEL = { open: 'Open', handled: 'Handled' };
export const MESSAGE_STATUSES = ['open', 'handled'];

/**
 * @param {string} topic
 * @returns {string}
 */
export function topicLabel(topic) {
  return TOPIC_LABEL[/** @type {keyof typeof TOPIC_LABEL} */ (topic)] ?? topic.replaceAll('_', ' ');
}

/**
 * @param {string} status
 * @returns {string}
 */
export function messageStatusLabel(status) {
  return MESSAGE_STATUS_LABEL[/** @type {keyof typeof MESSAGE_STATUS_LABEL} */ (status)] ?? status.replaceAll('_', ' ');
}

/**
 * @param {string} status
 * @returns {'good' | 'warn'}
 */
export function messageStatusTone(status) {
  return status === 'handled' ? 'good' : 'warn';
}

export const MESSAGE_TABS = [
  { id: 'open', label: 'Open', match: (/** @type {OfficeMessage} */ message) => message.open },
  { id: 'handled', label: 'Handled', match: (/** @type {OfficeMessage} */ message) => !message.open },
  { id: 'all', label: 'All', match: () => true },
];

const EMPTY = {
  open: ['No open messages', 'Messages that callers leave for the office appear here, the newest first.'],
  handled: ['No handled messages', 'A message moves here after you mark it handled.'],
  all: ['No messages yet', 'Messages appear here after a caller leaves one for the office.'],
};

/**
 * @param {OfficeMessage} message
 * @param {number} index
 * @param {boolean} animate
 * @param {(message: OfficeMessage) => void} onDetails
 */
function renderRow(message, index, animate, onDetails) {
  return h(
    'li',
    { class: `row ${animate ? 'appear' : ''}`.trim(), '--n': index },
    avatar(message.callerName),
    h(
      'div',
      { class: 'who' },
      h('div', {}, h('strong', { text: message.reference }), h('span', { class: 'muted', text: ` ${topicLabel(message.topic)}` })),
      h('span', { text: message.callerName }),
      h(
        'div',
        { class: 'meta' },
        pill(messageStatusLabel(message.status), messageStatusTone(message.status)),
        h('span', { text: formatDateTime(message.createdAt) }),
        h('span', { class: 'phone-no mono', text: message.phone }),
      ),
    ),
    h(
      'div',
      { class: 'actions' },
      h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-label': `Details for ${message.reference}, ${topicLabel(message.topic).toLowerCase()}, from ${message.callerName}`, onclick: () => onDetails(message) }, 'Details'),
    ),
  );
}

/**
 * The server sends the list with open messages first and the newest first in each group.
 * @param {HTMLElement} container
 * @param {OfficeMessage[]} messages
 * @param {string} tab
 * @param {boolean} animate
 * @param {(message: OfficeMessage) => void} onDetails
 */
export function renderMessages(container, messages, tab, animate, onDetails) {
  const active = MESSAGE_TABS.find((entry) => entry.id === tab) ?? MESSAGE_TABS[0];
  const shown = messages.filter(active.match);
  if (shown.length === 0) {
    const [title, text] = EMPTY[/** @type {keyof typeof EMPTY} */ (active.id)];
    replace(container, emptyState(title, text));
    return;
  }
  replace(container, h('ul', { class: 'list' }, shown.map((message, index) => renderRow(message, index, animate, onDetails))));
}
