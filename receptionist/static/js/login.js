import { api, errorMessage } from './api.js';
import { $ } from './dom.js';

const form = $('#login-form');
const field = /** @type {HTMLInputElement} */ ($('#password'));
const reveal = $('#reveal');
const submit = /** @type {HTMLButtonElement} */ ($('#submit'));
const alert = $('#error');

/** @param {string} message */
function fail(message) {
  alert.textContent = message;
  alert.hidden = false;
  field.classList.remove('shake');
  void field.offsetWidth;
  field.classList.add('shake');
  field.focus();
  field.select();
}

reveal.addEventListener('click', () => {
  const show = field.type === 'password';
  field.type = show ? 'text' : 'password';
  reveal.textContent = show ? 'Hide' : 'Show';
  reveal.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
});

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  alert.hidden = true;
  if (!field.value) {
    fail('Enter the admin password.');
    return;
  }
  submit.disabled = true;
  try {
    await api('/api/admin/login', { method: 'POST', body: { password: field.value } });
    window.location.assign('/');
  } catch (error) {
    fail(errorMessage(error));
    submit.disabled = false;
  }
});

async function start() {
  const [session, config] = await Promise.allSettled([api('/api/admin/session'), api('/api/config')]);
  if (session.status === 'fulfilled' && (!session.value.required || session.value.signedIn)) {
    window.location.replace('/');
    return;
  }
  if (config.status === 'fulfilled') {
    $('#business').textContent = config.value.businessName;
    document.title = `${config.value.businessName} admin sign in`;
  }
}

field.focus();
start();
