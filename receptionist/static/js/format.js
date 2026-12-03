const CALL_STATUS = {
  initiated: 'Ringing',
  answered: 'Answered',
  in_progress: 'In progress',
  completed: 'Completed',
  failed: 'Failed',
};

const OUTCOME = {
  booked: 'Booked',
  rescheduled: 'Rescheduled',
  cancelled: 'Cancelled',
  transferred: 'Transferred',
};

const TEXT_STATUS = {
  pending: 'Pending',
  queued: 'Queued',
  sent: 'Sent',
  routed: 'Routed',
  delivered: 'Delivered',
  read: 'Read',
  failed: 'Failed',
  blocked: 'Blocked',
  filtered: 'Filtered',
  cancelled: 'Cancelled',
};

const CHANNELS = { sms: 'SMS', whatsapp: 'WhatsApp', rcs: 'RCS', mms: 'MMS' };
const TEXT_PROBLEMS = new Set(['failed', 'blocked', 'filtered']);
const RESEND_STATUSES = new Set(['failed', 'blocked', 'filtered', 'cancelled', 'pending']);
const LOST_REASONS = new Set(['session_lost', 'agent_unreachable']);
const BOOKING_OUTCOMES = new Set(['booked', 'rescheduled', 'cancelled']);

/**
 * @param {Record<string, string>} labels
 * @param {string | null | undefined} key
 * @returns {string}
 */
function lookup(labels, key) {
  if (!key) return '';
  return labels[key] ?? key.replaceAll('_', ' ');
}

/** @param {string} status */
export const callStatusLabel = (status) => lookup(CALL_STATUS, status);
/** @param {string | null} outcome */
export const outcomeLabel = (outcome) => (outcome ? lookup(OUTCOME, outcome) : 'No outcome');
/** @param {string} status */
export const textStatusLabel = (status) => lookup(TEXT_STATUS, status);
/** @param {string} channel */
export const channelName = (channel) => CHANNELS[/** @type {keyof typeof CHANNELS} */ (channel)] ?? channel;

/**
 * @param {string | null} reason
 * @returns {string}
 */
export function endReasonLabel(reason) {
  if (!reason) return 'Not set';
  const text = reason.replaceAll('_', ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/**
 * @param {string} status
 * @returns {'good' | 'bad' | 'info' | ''}
 */
export function callStatusTone(status) {
  if (status === 'completed') return 'good';
  if (status === 'failed') return 'bad';
  return 'info';
}

/**
 * @param {string | null} outcome
 * @returns {'good' | 'info' | ''}
 */
export function outcomeTone(outcome) {
  if (outcome === 'booked' || outcome === 'rescheduled') return 'good';
  if (outcome === 'transferred') return 'info';
  return '';
}

/**
 * @param {string} status
 * @returns {'good' | 'bad' | 'info' | ''}
 */
export function textStatusTone(status) {
  if (status === 'delivered' || status === 'read') return 'good';
  if (TEXT_PROBLEMS.has(status)) return 'bad';
  if (status === 'cancelled') return '';
  return 'info';
}

/**
 * @param {string} status
 * @returns {'good' | 'warn' | 'bad' | ''}
 */
export function checkTone(status) {
  if (status === 'ok') return 'good';
  if (status === 'warn') return 'warn';
  if (status === 'fail') return 'bad';
  return '';
}

/**
 * @param {string} state
 * @returns {'good' | 'warn' | 'bad' | ''}
 */
export function agentTone(state) {
  if (state === 'connected' || state === 'serving') return 'good';
  if (state === 'refused') return 'bad';
  if (state === 'connecting' || state === 'not_running') return 'warn';
  return '';
}

/**
 * @param {string} state
 * @returns {string}
 */
export function agentLabel(state) {
  const labels = /** @type {Record<string, string>} */ ({
    connected: 'Agent connected',
    serving: 'Sent dials this app',
    connecting: 'Agent connecting',
    refused: 'Agent refused',
    not_running: 'Agent not running',
    stopped: 'Agent stopped',
  });
  return labels[state] ?? `Agent ${state}`;
}

/**
 * @param {{ status: string, endReason: string | null }} call
 * @returns {boolean}
 */
export function callNeedsAttention(call) {
  return call.status === 'failed' || (call.endReason !== null && LOST_REASONS.has(call.endReason));
}

/**
 * @param {{ outcome: string | null }} call
 * @returns {boolean}
 */
export function callIsBooking(call) {
  return call.outcome !== null && BOOKING_OUTCOMES.has(call.outcome);
}

/**
 * @param {{ upcoming: boolean, smsStatus: string }} appointment
 * @returns {boolean}
 */
export function appointmentNeedsAttention(appointment) {
  return appointment.upcoming && TEXT_PROBLEMS.has(appointment.smsStatus);
}

/**
 * @param {{ upcoming: boolean, smsStatus: string }} appointment
 * @returns {boolean}
 */
export function canResend(appointment) {
  return appointment.upcoming && RESEND_STATUSES.has(appointment.smsStatus);
}

/**
 * @param {number | null | undefined} seconds
 * @returns {string}
 */
export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return '';
  const whole = Math.round(seconds);
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  if (minutes === 0) return `${rest} s`;
  return rest === 0 ? `${minutes} min` : `${minutes} min ${rest} s`;
}

/** @type {string | undefined} */
let timeZone;

/**
 * Shows every time in the business time zone, so a call and an appointment use the same clock.
 * @param {string | undefined} zone
 */
export function setTimeZone(zone) {
  timeZone = zone;
}

/**
 * @param {string | null | undefined} iso
 * @returns {string}
 */
export function formatDateTime(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return date
    .toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone })
    .replaceAll('\u202f', ' ');
}

/**
 * @param {string | null | undefined} iso
 * @returns {string}
 */
export function formatClock(iso) {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return date
    .toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit', timeZone })
    .replaceAll('\u202f', ' ');
}
