import { api, errorMessage } from './api.js';
import { $, closeOnBackdrop, h, replace } from './dom.js';
import { callStatusLabel, callStatusTone, channelName, endReasonLabel, formatClock, formatDateTime, formatDuration, outcomeLabel, outcomeTone, textStatusLabel, textStatusTone } from './format.js';
import { fact, pill } from './parts.js';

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

/** @param {any} appointment */
function renderAppointment(appointment) {
  return h(
    'li',
    { class: 'appt-card' },
    h('div', {}, h('strong', { text: appointment.customerName }), h('span', { class: 'muted', text: ` ${appointment.service}` })),
    h(
      'div',
      { class: 'meta' },
      h('span', { text: `${appointment.localDate}, ${appointment.localTime}` }),
      pill(appointment.status.charAt(0).toUpperCase() + appointment.status.slice(1), appointment.status === 'booked' ? 'good' : ''),
      pill(`Text ${textStatusLabel(appointment.smsStatus).toLowerCase()}`, textStatusTone(appointment.smsStatus)),
      appointment.smsChannel ? pill(channelName(appointment.smsChannel), '') : null,
    ),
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
      call.transcript.length ? h('ol', { class: 'chat', 'aria-label': 'Transcript' }, call.transcript.map(renderLine)) : h('p', { class: 'muted', style: 'margin-top: 10px', text: 'Nothing was said on this call.' }),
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
        : h('p', { class: 'muted', style: 'margin-top: 10px', text: 'No events were recorded.' }),
    ),
    h(
      'section',
      { class: 'dialog-section' },
      h('h3', { text: 'Appointments made on this call' }),
      call.appointments.length ? h('ul', { class: 'list' }, call.appointments.map(renderAppointment)) : h('p', { class: 'muted', style: 'margin-top: 10px', text: 'This call did not book an appointment.' }),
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
