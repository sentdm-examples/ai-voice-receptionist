import { avatar } from './avatar.js';
import { h, replace } from './dom.js';
import { appointmentNeedsAttention, channelName, textStatusLabel, textStatusTone } from './format.js';
import { emptyState, pill } from './parts.js';

/**
 * @typedef {{ id: string, customerName: string, service: string, startsAt: string, localDate: string, localTime: string, phone: string, smsPhone: string, status: string, upcoming: boolean, smsStatus: string, smsReason: string | null, smsChannel: string | null, callId: string | null, revision: number }} Appointment
 */

export const APPOINTMENT_TABS = [
  { id: 'upcoming', label: 'Upcoming', match: (/** @type {Appointment} */ a) => a.upcoming },
  { id: 'all', label: 'All', match: () => true },
  { id: 'attention', label: 'Needs attention', match: appointmentNeedsAttention },
];

const EMPTY = {
  upcoming: ['No upcoming appointments', 'Appointments the assistant books on a call appear here.'],
  all: ['No appointments yet', 'Appointments appear here after the assistant books one.'],
  attention: ['Nothing needs attention', 'Every confirmation text for an upcoming booking was sent or delivered.'],
};

/**
 * @param {string} status
 * @returns {'good' | ''}
 */
export function bookingTone(status) {
  return status === 'booked' ? 'good' : '';
}

/**
 * @param {Appointment} appointment
 * @param {number} index
 * @param {boolean} animate
 * @param {(appointment: Appointment) => void} onDetails
 */
function renderRow(appointment, index, animate, onDetails) {
  return h(
    'li',
    { class: `row ${animate ? 'appear' : ''} ${appointmentNeedsAttention(appointment) ? 'attention' : ''}`.trim(), '--n': index },
    avatar(appointment.customerName),
    h(
      'div',
      { class: 'who' },
      h('div', {}, h('strong', { text: appointment.customerName })),
      h('span', { text: appointment.service }),
      h(
        'div',
        { class: 'meta' },
        h('span', { text: `${appointment.localDate}, ${appointment.localTime}` }),
        h('span', { class: 'phone-no mono', text: appointment.phone }),
        pill(appointment.status.charAt(0).toUpperCase() + appointment.status.slice(1), bookingTone(appointment.status)),
        pill(`Text ${textStatusLabel(appointment.smsStatus).toLowerCase()}`, textStatusTone(appointment.smsStatus), appointment.smsReason ?? undefined),
        appointment.smsChannel ? pill(channelName(appointment.smsChannel), '') : null,
      ),
    ),
    h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-label': `Details for ${appointment.customerName}, ${appointment.localDate}`, onclick: () => onDetails(appointment) }, 'Details')),
  );
}

/**
 * @param {HTMLElement} container
 * @param {Appointment[]} appointments
 * @param {string} tab
 * @param {boolean} animate
 * @param {(appointment: Appointment) => void} onDetails
 */
export function renderAppointments(container, appointments, tab, animate, onDetails) {
  const active = APPOINTMENT_TABS.find((entry) => entry.id === tab) ?? APPOINTMENT_TABS[0];
  const shown = appointments.filter(active.match);
  if (active.id === 'upcoming') shown.reverse();
  if (shown.length === 0) {
    const [title, text] = EMPTY[/** @type {keyof typeof EMPTY} */ (active.id)];
    replace(container, emptyState(title, text));
    return;
  }
  replace(container, h('ul', { class: 'list' }, shown.map((appointment, index) => renderRow(appointment, index, animate, onDetails))));
}
