import type { ConnectionStatus } from '../../types/connections'

export type Provider = 'google' | 'microsoft'

export const PROVIDER_LABELS: Record<string, string> = {
  google: 'Google',
  microsoft: 'Microsoft',
}

const CALENDAR_APPS: Record<string, string> = { google: 'Google Calendar', microsoft: 'Outlook' }
const MAIL_APPS: Record<string, string> = { google: 'Gmail', microsoft: 'Outlook' }

export const STATUS_LABELS: Record<ConnectionStatus, string> = {
  active: 'Conectada',
  needs_reauth: 'Requiere reconexión',
}

export function providerLabel(provider: string): string {
  return PROVIDER_LABELS[provider] ?? provider
}

/** Name of the calendar application of an account's provider, e.g. "Outlook". */
export function calendarAppLabel(provider: string): string {
  return CALENDAR_APPS[provider] ?? providerLabel(provider)
}

/** Name of the mail application of an account's provider, e.g. "Gmail". */
export function mailAppLabel(provider: string): string {
  return MAIL_APPS[provider] ?? providerLabel(provider)
}
