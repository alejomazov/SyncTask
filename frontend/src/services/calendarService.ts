import type {
  CalendarEvent,
  CalendarEventInput,
  CalendarEventsResponse,
  CalendarEventUpdate,
  ResponseChoice,
} from '../types/calendar'
import { apiFetch } from './apiClient'

function eventPath(event: CalendarEvent): string {
  return `/calendar/events/${event.account_id}/${encodeURIComponent(event.id)}`
}

export const calendarService = {
  listEvents: (from: Date, to: Date) => {
    const query = new URLSearchParams({ from: from.toISOString(), to: to.toISOString() })
    return apiFetch<CalendarEventsResponse>(`/calendar/events?${query}`)
  },
  createEvent: (input: CalendarEventInput) =>
    apiFetch<CalendarEvent>('/calendar/events', { method: 'POST', body: JSON.stringify(input) }),
  updateEvent: (event: CalendarEvent, changes: CalendarEventUpdate) =>
    apiFetch<CalendarEvent>(eventPath(event), {
      method: 'PATCH',
      body: JSON.stringify(changes),
    }),
  respond: (event: CalendarEvent, response: ResponseChoice) =>
    apiFetch<CalendarEvent>(`${eventPath(event)}/response`, {
      method: 'POST',
      body: JSON.stringify({ response }),
    }),
}
