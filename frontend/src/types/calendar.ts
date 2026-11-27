import type { ConnectionStatus } from './connections'

export interface CalendarEvent {
  id: string
  account_id: string
  account_email: string
  provider: string
  title: string
  /** ISO date for all-day events, ISO date-time with offset otherwise. */
  start: string
  end: string
  all_day: boolean
  location: string | null
  html_link: string | null
  /** The user organizes it, so it can be edited; its guests are told of the changes. */
  editable: boolean
  is_organizer: boolean
  organizer_email: string | null
  /** Other people invited. */
  guest_count: number
  /** The user's answer to an invitation; null when the user organizes the event. */
  my_response: InvitationResponse | null
}

export type InvitationResponse = 'needs_action' | 'accepted' | 'declined' | 'tentative'
export type ResponseChoice = Exclude<InvitationResponse, 'needs_action'>

export interface CalendarAccountResult {
  account_id: string
  account_email: string
  provider: string
  status: ConnectionStatus
  /** Whether events can be created in this account. */
  write_enabled: boolean
  error: 'needs_reauth' | 'provider_unavailable' | null
}

/** A timed event takes `start` and `end`; an all-day one takes the dates instead. */
export interface CalendarEventInput {
  account_id: string
  title: string
  description: string | null
  location: string | null
  all_day: boolean
  start?: string
  end?: string
  start_date?: string
  /** Last day, included; null for a single day. */
  end_date?: string | null
}

/** Changes to an event: the title, the place and the whole timing are sent again. */
export type CalendarEventUpdate = Omit<CalendarEventInput, 'account_id' | 'description'>

export interface CalendarEventsResponse {
  events: CalendarEvent[]
  accounts: CalendarAccountResult[]
}
