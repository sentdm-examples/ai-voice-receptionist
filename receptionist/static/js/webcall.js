import { ApiError, api, errorMessage } from './api.js';
import { $ } from './dom.js';

const SDK_URL = '/static/vendor/sent-voice-client/sent-voice-client.js';
const TOKEN_URL = '/api/admin/web-call/token';

/**
 * @typedef {{ available: boolean, number: string | null, code: string | null, reason: string | null }} WebCall
 * @typedef {{ on: (event: string, listener: (detail?: any) => void) => void, hangup: () => Promise<void> }} Call
 * @typedef {{ register: () => Promise<void>, connect: (options: { to: string }) => Promise<Call>, destroy?: () => unknown }} Client
 */

/** @type {Client | null} */
let client = null;
/** @type {Call | null} */
let current = null;
/** @type {string | null} */
let target = null;

/**
 * The token is plain text, so it does not go through api(), which reads JSON.
 * @returns {Promise<string>}
 */
async function fetchToken() {
  /** @type {Response} */
  let response;
  try {
    response = await fetch(TOKEN_URL, { method: 'POST', credentials: 'same-origin' });
  } catch {
    throw new ApiError('The server could not be reached. Check your connection and try again.', 0);
  }
  if (response.status === 401) {
    window.location.assign('/login');
    return new Promise(() => {});
  }
  if (!response.ok) {
    /** @type {any} */
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    throw new ApiError(data?.error ?? `The request failed with status ${response.status}.`, response.status, data?.code);
  }
  return response.text();
}

/**
 * @param {string} text
 * @param {'idle' | 'busy' | 'live' | 'error'} [state]
 */
function setStatus(text, state = 'idle') {
  const node = $('#webcall-status');
  node.textContent = text;
  node.dataset.state = state;
}

/** @param {boolean} calling */
function setCalling(calling) {
  /** @type {HTMLButtonElement} */ ($('#webcall-call')).disabled = calling || target === null;
  /** @type {HTMLButtonElement} */ ($('#webcall-hangup')).disabled = !calling;
}

function finish() {
  current = null;
  setCalling(false);
}

/** @param {any} error */
function describe(error) {
  if (error?.name === 'MediaPermissionError') return 'The microphone is blocked. Allow it for this site and call again.';
  return errorMessage(error);
}

async function startCall() {
  if (target === null) return;
  setCalling(true);
  setStatus('Registering', 'busy');
  try {
    if (client === null) {
      const { SentVoice } = await import(SDK_URL);
      client = /** @type {Client} */ (new SentVoice({ tokenProvider: fetchToken }));
    }
    await client.register();
    const call = await client.connect({ to: target });
    current = call;
    setStatus('Ringing', 'busy');
    call.on('ringing', () => setStatus('Ringing', 'busy'));
    call.on('connected', () => setStatus('Connected. Speak now.', 'live'));
    call.on('disconnected', (detail) => {
      if (detail?.error) setStatus(`Ended. ${detail.error.message ?? detail.error.code ?? 'The call failed.'}`, 'error');
      else setStatus('Ended', 'idle');
      finish();
    });
  } catch (error) {
    setStatus(describe(error), 'error');
    finish();
  }
}

async function endCall() {
  if (current === null) return;
  try {
    await current.hangup();
  } catch (error) {
    setStatus(describe(error), 'error');
    finish();
  }
}

/**
 * Fills the Call from your browser card and wires its buttons.
 */
export async function initWebCall() {
  $('#webcall-call').addEventListener('click', startCall);
  $('#webcall-hangup').addEventListener('click', endCall);
  try {
    /** @type {WebCall} */
    const data = await api('/api/admin/web-call');
    target = data.available ? data.number : null;
    $('#webcall-number').textContent = data.number ?? 'None';
    if (data.available) {
      setStatus('Ready');
    } else {
      setStatus(data.reason ?? 'A browser call is not available.', 'error');
    }
  } catch (error) {
    setStatus(`The call setup could not be loaded. ${errorMessage(error)}`, 'error');
  }
  setCalling(false);
}
