import { api, errorMessage } from './api.js';
import { $, closeOnBackdrop, h, replace, rollButton, toast } from './dom.js';
import { canResend, channelName, formatDateTime, textStatusLabel, textStatusTone } from './format.js';
import { fact, pill } from './parts.js';

/**
 * @param {{ onChange: () => void, onOpenCall: (id: string) => void }} hooks
 * @returns {(appointment: { id: string, customerName: string }) => Promise<void>}
 */
export function initAppointmentDetails({ onChange, onOpenCall }) {
  const dialog = /** @type {HTMLDialogElement} */ ($('#appointment-dialog'));
  const title = $('#appointment-title');
  const body = $('#appointment-body');
  closeOnBackdrop(dialog);
  $('#appointment-close').addEventListener('click', () => dialog.close());

  /** @type {any} */
  let current = null;
  let resending = false;

  async function resend() {
    resending = true;
    render(current);
    try {
      current = await api(`/api/admin/appointments/${encodeURIComponent(current.id)}/resend-text`, { method: 'POST' });
      onChange();
    } catch (error) {
      toast(errorMessage(error));
    } finally {
      resending = false;
      render(current);
    }
  }

  /** @param {any} appointment */
  function render(appointment) {
    title.textContent = `${appointment.customerName}, ${appointment.localDate}`;
    const callId = appointment.callId;
    replace(
      body,
      h(
        'dl',
        { class: 'details' },
        fact('Service', appointment.service),
        fact('When', `${appointment.localDate}, ${appointment.localTime}`),
        fact('Status', appointment.status.charAt(0).toUpperCase() + appointment.status.slice(1)),
        fact('Booked', formatDateTime(appointment.createdAt)),
        fact('Customer phone', appointment.phoneFull, 'mono'),
        fact('Text sent to', appointment.smsPhoneFull, 'mono'),
        fact('Template', appointment.smsTemplate ?? 'Not set', 'mono'),
        fact('Attempts', String(appointment.smsAttempts)),
        fact('Message id', appointment.smsMessageId ?? 'None yet', 'mono'),
        fact('Channel', appointment.smsChannel ? channelName(appointment.smsChannel) : 'Not routed yet'),
      ),
      h('div', { class: 'details-actions' }, pill(`Text ${textStatusLabel(appointment.smsStatus).toLowerCase()}`, textStatusTone(appointment.smsStatus))),
      appointment.smsReason ? h('p', { class: 'reason', style: 'margin-bottom: 18px', text: appointment.smsReason }) : null,
      h(
        'div',
        { class: 'details-actions' },
        callId ? h('button', { type: 'button', class: 'btn btn-ghost btn-sm', onclick: () => onOpenCall(callId) }, 'Open the call') : h('span', { class: 'muted', text: 'This appointment was not made on a call.' }),
        canResend(appointment) ? rollButton('Resend text', { class: 'btn-primary btn-sm', disabled: resending, onclick: resend }) : null,
      ),
    );
  }

  return async (appointment) => {
    current = null;
    title.textContent = appointment.customerName;
    replace(body, h('p', { class: 'muted', text: 'Loading details.' }));
    if (!dialog.open) dialog.showModal();
    try {
      current = await api(`/api/admin/appointments/${encodeURIComponent(appointment.id)}`);
      render(current);
    } catch (error) {
      replace(body, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  };
}
