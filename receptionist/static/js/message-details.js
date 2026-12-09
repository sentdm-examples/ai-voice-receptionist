import { api, errorMessage } from './api.js';
import { $, closeOnBackdrop, h, replace, rollButton, toast } from './dom.js';
import { formatDateTime } from './format.js';
import { MESSAGE_STATUSES, messageStatusLabel, messageStatusTone, topicLabel } from './messages.js';
import { fact, pill } from './parts.js';

/**
 * The details of one message in its dialog, with a button that marks it handled or opens it again.
 * @param {{ onChange: () => void, onOpenCall: (id: string) => void }} hooks
 * @returns {(message: { reference: string, callerName: string }) => Promise<void>}
 */
export function initMessageDetails({ onChange, onOpenCall }) {
  const dialog = /** @type {HTMLDialogElement} */ ($('#message-dialog'));
  const title = $('#message-title');
  const body = $('#message-body');
  closeOnBackdrop(dialog);
  $('#message-close').addEventListener('click', () => dialog.close());

  /** @type {any} */
  let current = null;
  let busy = false;

  /** @param {string} status */
  async function setStatus(status) {
    busy = true;
    render(current);
    try {
      current = await api(`/api/admin/messages/${encodeURIComponent(current.reference)}/status`, { method: 'POST', body: { status } });
      onChange();
    } catch (error) {
      toast(errorMessage(error));
    } finally {
      busy = false;
      render(current);
    }
  }

  /** @param {any} message */
  function render(message) {
    title.textContent = `${message.reference}, ${topicLabel(message.topic).toLowerCase()}`;
    const next = message.open ? MESSAGE_STATUSES[1] : MESSAGE_STATUSES[0];
    const callId = message.callId;
    replace(
      body,
      h(
        'dl',
        { class: 'details' },
        fact('Topic', topicLabel(message.topic)),
        fact('Name', message.callerName),
        fact('Left', formatDateTime(message.createdAt)),
        fact('Last change', formatDateTime(message.updatedAt)),
        fact('Caller ID', message.phoneFull || 'Hidden number', 'mono'),
        fact('Callback number the caller gave', message.callbackPhoneFull || 'None given', 'mono'),
      ),
      h('div', { class: 'details-actions' }, pill(messageStatusLabel(message.status), messageStatusTone(message.status))),
      h('section', { class: 'dialog-section' }, h('h3', { text: 'What the caller said' }), h('p', { class: 'wo-text', text: message.body })),
      h('p', { class: 'muted mb-18', text: 'The office reads this and calls back. The app sends no text about a message.' }),
      h(
        'div',
        { class: 'details-actions' },
        callId ? h('button', { type: 'button', class: 'btn btn-ghost btn-sm', onclick: () => onOpenCall(callId) }, 'Open the call') : h('span', { class: 'muted', text: 'This message was not left on a call.' }),
        rollButton(message.open ? 'Mark handled' : 'Reopen', { class: 'btn-primary btn-sm', disabled: busy, onclick: () => setStatus(next) }),
      ),
    );
  }

  return async (message) => {
    current = null;
    title.textContent = message.reference;
    replace(body, h('p', { class: 'muted', text: 'Loading details.' }));
    if (!dialog.open) dialog.showModal();
    try {
      current = await api(`/api/admin/messages/${encodeURIComponent(message.reference)}`);
      render(current);
    } catch (error) {
      replace(body, h('p', { class: 'alert-error', role: 'alert', text: errorMessage(error) }));
    }
  };
}
