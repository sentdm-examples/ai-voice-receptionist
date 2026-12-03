import { avatar } from './avatar.js';
import { h, replace } from './dom.js';
import { callIsBooking, callNeedsAttention, callStatusLabel, callStatusTone, formatDateTime, formatDuration, outcomeLabel, outcomeTone } from './format.js';
import { emptyState, pill } from './parts.js';

/**
 * @typedef {{ id: string, caller: string, status: string, outcome: string | null, endReason: string | null, failureReason: string | null, turns: number, startedAt: string, endedAt: string | null, durationSeconds: number | null }} Call
 */

export const CALL_TABS = [
  { id: 'all', label: 'All', match: () => true },
  { id: 'booked', label: 'Booked', match: callIsBooking },
  { id: 'transferred', label: 'Transferred', match: (/** @type {Call} */ call) => call.outcome === 'transferred' },
  { id: 'attention', label: 'Needs attention', match: callNeedsAttention },
];

const EMPTY = {
  all: ['No calls yet', 'Calls appear here after someone phones your Sent number.'],
  booked: ['No booked calls', 'Calls that booked, moved or cancelled an appointment appear here.'],
  transferred: ['No transferred calls', 'Calls the assistant handed to the front desk appear here.'],
  attention: ['Nothing needs attention', 'Every call ended normally.'],
};

/**
 * @param {Call} call
 * @param {number} index
 * @param {boolean} animate
 * @param {(call: Call) => void} onDetails
 */
function renderRow(call, index, animate, onDetails) {
  const duration = formatDuration(call.durationSeconds);
  return h(
    'li',
    { class: `row ${animate ? 'appear' : ''} ${callNeedsAttention(call) ? 'attention' : ''}`.trim(), '--n': index },
    avatar(call.caller),
    h(
      'div',
      { class: 'who' },
      h('div', {}, h('strong', { class: 'mono', text: call.caller })),
      h(
        'div',
        { class: 'meta' },
        pill(callStatusLabel(call.status), callStatusTone(call.status)),
        pill(outcomeLabel(call.outcome), outcomeTone(call.outcome)),
        h('span', { text: `${call.turns} ${call.turns === 1 ? 'turn' : 'turns'}` }),
        duration ? h('span', { text: duration }) : null,
        h('span', { text: formatDateTime(call.startedAt) }),
      ),
    ),
    h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-label': `Details for the call from ${call.caller}`, onclick: () => onDetails(call) }, 'Details')),
  );
}

/**
 * @param {HTMLElement} container
 * @param {Call[]} calls
 * @param {string} tab
 * @param {boolean} animate
 * @param {(call: Call) => void} onDetails
 */
export function renderCalls(container, calls, tab, animate, onDetails) {
  const active = CALL_TABS.find((entry) => entry.id === tab) ?? CALL_TABS[0];
  const shown = calls.filter(active.match);
  if (shown.length === 0) {
    const [title, text] = EMPTY[/** @type {keyof typeof EMPTY} */ (active.id)];
    replace(container, emptyState(title, text));
    return;
  }
  replace(container, h('ul', { class: 'list' }, shown.map((call, index) => renderRow(call, index, animate, onDetails))));
}
