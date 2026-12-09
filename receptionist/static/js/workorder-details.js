import { api, errorMessage } from './api.js';
import { $, closeOnBackdrop, h, replace, rollButton, toast } from './dom.js';
import { channelName, formatDateTime, textStatusLabel, textStatusTone } from './format.js';
import { fact, pill } from './parts.js';
import { STATUSES, canResendWorkOrderText, statusLabel, urgencyLabel, urgencyTone, workOrderStatusTone } from './workorders.js';

const SAFETY_QUESTIONS = {
  gas_smell: 'Smells gas',
  carbon_monoxide_alarm: 'Carbon monoxide alarm',
  water_near_outlets: 'Water near outlets',
  fire_or_smoke: 'Fire, smoke or sparking',
};

/**
 * The details of one work order in its details dialog, with a status change and a resend.
 * @param {{ onChange: () => void, onOpenCall: (id: string) => void }} hooks
 * @returns {(order: { ticket: string, tenantName: string }) => Promise<void>}
 */
export function initWorkOrderDetails({ onChange, onOpenCall }) {
  const dialog = /** @type {HTMLDialogElement} */ ($('#work-order-dialog'));
  const title = $('#work-order-title');
  const body = $('#work-order-body');
  closeOnBackdrop(dialog);
  $('#work-order-close').addEventListener('click', () => dialog.close());

  /** @type {any} */
  let current = null;
  let busy = false;

  /**
   * @param {string} path
   * @param {unknown} [payload]
   */
  async function send(path, payload) {
    busy = true;
    render(current);
    try {
      current = await api(path, { method: 'POST', body: payload });
      onChange();
    } catch (error) {
      toast(errorMessage(error));
    } finally {
      busy = false;
      render(current);
    }
  }

  /** @param {any} order */
  function statusForm(order) {
    const select = /** @type {HTMLSelectElement} */ (
      h(
        'select',
        { id: 'work-order-status', disabled: busy },
        STATUSES.map((status) => h('option', { value: status, selected: status === order.status, text: statusLabel(status) })),
      )
    );
    return h(
      'div',
      { class: 'wo-form' },
      h('label', { for: 'work-order-status' }, 'Change status', select),
      rollButton('Update status', {
        class: 'btn-primary btn-sm',
        disabled: busy,
        onclick: () => {
          if (select.value === order.status) {
            toast(`The request is already ${statusLabel(order.status).toLowerCase()}.`);
            return;
          }
          send(`/api/admin/work-orders/${encodeURIComponent(order.ticket)}/status`, { status: select.value });
        },
      }),
    );
  }

  /** @param {any} order */
  function render(order) {
    title.textContent = `${order.ticket}, unit ${order.unit}`;
    const callId = order.callId;
    const answers = Object.entries(SAFETY_QUESTIONS).map(([key, label]) => pill(`${label}: ${order.safetyAnswers[key] ? 'Yes' : 'No'}`, order.safetyAnswers[key] ? 'bad' : ''));
    replace(
      body,
      h(
        'dl',
        { class: 'details' },
        fact('Category', order.category),
        fact('Tenant', order.tenantName),
        fact('Unit', order.unit),
        fact('Reported', formatDateTime(order.createdAt)),
        fact('Last change', formatDateTime(order.updatedAt)),
        fact('Caller ID, where texts go', order.phoneFull || 'Hidden number', 'mono'),
        fact('Number the caller gave', order.callbackPhoneFull || 'None given', 'mono'),
        fact('Template', order.smsTemplate ?? 'Not set', 'mono'),
        fact('Attempts', String(order.smsAttempts)),
        fact('Message id', order.smsMessageId ?? 'None yet', 'mono'),
        fact('Channel', order.smsChannel ? channelName(order.smsChannel) : 'Not routed yet'),
      ),
      h(
        'div',
        { class: 'details-actions' },
        pill(urgencyLabel(order.urgency), urgencyTone(order.urgency)),
        pill(statusLabel(order.status), workOrderStatusTone(order.status)),
        pill(`Text ${textStatusLabel(order.smsStatus).toLowerCase()}`, textStatusTone(order.smsStatus)),
        order.needsOffice ? pill('Needs the office', 'warn') : null,
      ),
      order.needsOffice ? h('p', { class: 'reason mb-18', text: order.needsOfficeReason ?? 'This ticket needs a person at the office.' }) : null,
      order.smsReason ? h('p', { class: 'reason mb-18', text: order.smsReason }) : null,
      h('section', { class: 'dialog-section' }, h('h3', { text: 'What the tenant said' }), h('p', { class: 'wo-text', text: order.description })),
      h('section', { class: 'dialog-section' }, h('h3', { text: 'Safety answers' }), h('div', { class: 'wo-safety' }, answers)),
      statusForm(order),
      h(
        'div',
        { class: 'details-actions' },
        callId ? h('button', { type: 'button', class: 'btn btn-ghost btn-sm', onclick: () => onOpenCall(callId) }, 'Open the call') : h('span', { class: 'muted', text: 'This ticket was not made on a call.' }),
        canResendWorkOrderText(order)
          ? rollButton('Resend text', { class: 'btn-primary btn-sm', disabled: busy, onclick: () => send(`/api/admin/work-orders/${encodeURIComponent(order.ticket)}/resend-text`) })
          : null,
      ),
    );
  }

  return async (order) => {
    current = null;
    title.textContent = order.ticket;
    replace(body, h('p', { class: 'muted', text: 'Loading details.' }));
    if (!dialog.open) dialog.showModal();
    try {
      current = await api(`/api/admin/work-orders/${encodeURIComponent(order.ticket)}`);
      render(current);
    } catch (error) {
      replace(body, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  };
}
