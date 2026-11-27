import type { MailMessageDetail, MailMessagesResponse, MailUnreadSummary } from '../types/mail'
import { apiFetch } from './apiClient'

export const mailService = {
  listMessages: (limit: number, unreadOnly = false) =>
    apiFetch<MailMessagesResponse>(`/mail/messages?limit=${limit}&unread=${unreadOnly}`),
  unreadSummary: (limit: number) => apiFetch<MailUnreadSummary>(`/mail/unread?limit=${limit}`),
  getMessage: (accountId: string, messageId: string) =>
    apiFetch<MailMessageDetail>(`/mail/messages/${accountId}/${encodeURIComponent(messageId)}`),
}
