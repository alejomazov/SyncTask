import { useOutletContext } from 'react-router-dom'

import type { MailUnreadSummary } from '../types/mail'

/** Largest number of unread messages counted; beyond it the count shows a plus sign. */
export const UNREAD_LIMIT = 25

export interface LayoutContext {
  /** Unread inbox count and newest message; null while loading or when it could not be read. */
  unread: MailUnreadSummary | null
}

export function useLayoutContext() {
  return useOutletContext<LayoutContext>()
}

export function unreadLabel(count: number): string {
  return count >= UNREAD_LIMIT ? `${UNREAD_LIMIT}+` : String(count)
}
