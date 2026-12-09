import { api, errorMessage } from './api.js';
import { $, closeOnBackdrop, h, replace } from './dom.js';
import { callStatusLabel, callStatusTone, endReasonLabel, formatClock, formatDateTime, formatDuration, outcomeLabel, outcomeTone, textStatusLabel, textStatusTone } from './format.js';
import { messageStatusLabel, messageStatusTone, topicLabel } from './messages.js';
import { fact, pill } from './parts.js';
import { statusLabel, urgencyLabel, urgencyTone, workOrderStatusTone } from './workorders.js';

/**
 * @param {{ speaker: string, text: string, at: string }} line
 */
function renderLine(line) {
  if (line.speaker === 'tool') return h('li', { class: 'tool', text: line.text });
  const caller = line.speaker === 'caller';
  return h(
    'li',
    { class: caller ? 'caller' : 'agent' },
    h('div', { class: caller ? 'said' : 'bubble', text: line.text }),
    h('time', { datetime: line.at, text: `${caller ? 'Caller' : 'Assistant'}, ${formatClock(line.at)}` }),
  );
}

/** @param {any} order */
function renderWorkOrder(order) {
  return h(
    'li',
    { class: 'ticket-card' },
    h('div', {}, h('strong', { text: order.ticket }), h('span', { class: 'muted', text: ` Unit ${order.unit}, ${order.category}` })),
    h(
      'div',
      { class: 'meta' },
      pill(urgencyLabel(order.urgency), urgencyTone(order.urgency)),
      pill(statusLabel(order.status), workOrderStatusTone(order.status)),
      pill(`Text ${textStatusLabel(order.smsStatus).toLowerCase()}`, textStatusTone(order.smsStatus)),
      order.needsOffice ? pill('Needs the office', 'warn', order.needsOfficeReason ?? undefined) : null,
    ),
  );
}

/** @param {any} message */
function renderMessage(message) {
  return h(
    'li',
    { class: 'ticket-card' },
    h('div', {}, h('strong', { text: message.reference }), h('span', { class: 'muted', text: ` ${topicLabel(message.topic)}, ${message.callerName}` })),
    h('div', { class: 'meta' }, pill(messageStatusLabel(message.status), messageStatusTone(message.status))),
    h('p', { text: message.body }),
  );
}

/** @param {any} call */
function renderBody(call) {
  return [
    h(
      'dl',
      { class: 'details' },
      fact('Caller', call.callerFull ?? call.caller, 'mono'),
      fact('Our number', call.number ?? 'Not recorded', 'mono'),
      fact('Status', callStatusLabel(call.status)),
      fact('Outcome', outcomeLabel(call.outcome)),
      fact('End reason', endReasonLabel(call.endReason)),
      fact('Failure reason', call.failureReason ?? 'None'),
      fact('Duration', formatDuration(call.durationSeconds) || 'Not finished'),
      fact('Started', formatDateTime(call.startedAt)),
    ),
    h('div', { class: 'details-actions' }, pill(callStatusLabel(call.status), callStatusTone(call.status)), pill(outcomeLabel(call.outcome), outcomeTone(call.outcome))),
    h(
      'section',
      { class: 'dialog-section' },
      h('h3', { text: 'Transcript' }),
      call.transcript.length ? h('ol', { class: 'chat', 'aria-label': 'Transcript' }, call.transcript.map(renderLine)) : h('p', { class: 'muted mt-10', text: 'Nothing was said on this call.' }),
    ),
    h(
      'section',
      { class: 'dialog-section' },
      h('h3', { text: 'Events' }),
      call.events.length
        ? h(
            'ol',
            { class: 'events' },
            call.events.map((/** @type {{ event: string, at: string, detail: string | null }} */ event) =>
              h('li', {}, h('span', { class: 'name', text: event.event }), h('time', { datetime: event.at, text: formatClock(event.at) }), event.detail ? h('span', { class: 'detail', text: event.detail }) : null),
            ),
          )
        : h('p', { class: 'muted mt-10', text: 'No events were recorded.' }),
    ),
    h(
      'section',
      { class: 'dialog-section' },
      h('h3', { text: 'Work orders made on this call' }),
      call.workOrders.length ? h('ul', { class: 'list' }, call.workOrders.map(renderWorkOrder)) : h('p', { class: 'muted mt-10', text: 'This call did not log a work order.' }),
    ),
    h(
      'section',
      { class: 'dialog-section' },
      h('h3', { text: 'Messages left on this call' }),
      call.messages.length ? h('ul', { class: 'list' }, call.messages.map(renderMessage)) : h('p', { class: 'muted mt-10', text: 'This call did not leave a message.' }),
    ),
  ];
}

/**
 * @returns {(call: { id: string, caller: string }) => Promise<void>}
 */
export function initCallDetails() {
  const dialog = /** @type {HTMLDialogElement} */ ($('#call-dialog'));
  const title = $('#call-title');
  const body = $('#call-body');
  closeOnBackdrop(dialog);
  $('#call-close').addEventListener('click', () => dialog.close());

  return async (call) => {
    title.textContent = call.caller ? `Call from ${call.caller}` : 'Call details';
    replace(body, h('p', { class: 'muted', text: 'Loading details.' }));
    if (!dialog.open) dialog.showModal();
    try {
      const detail = await api(`/api/admin/calls/${encodeURIComponent(call.id)}`);
      title.textContent = `Call from ${detail.caller}`;
      replace(body, ...renderBody(detail));
    } catch (error) {
      replace(body, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  };
}
