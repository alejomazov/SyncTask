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
}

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

export interface CalendarEventsResponse {
  events: CalendarEvent[]
  accounts: CalendarAccountResult[]
}
