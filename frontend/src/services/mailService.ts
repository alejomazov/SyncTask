import type {
  MailMessage,
  MailMessageDetail,
  MailMessagesResponse,
  MailSendInput,
  MailSent,
  MailUnreadSummary,
} from '../types/mail'
import { apiFetch } from './apiClient'

export const mailService = {
  listMessages: (limit: number, unreadOnly = false) =>
    apiFetch<MailMessagesResponse>(`/mail/messages?limit=${limit}&unread=${unreadOnly}`),
  unreadSummary: (limit: number) => apiFetch<MailUnreadSummary>(`/mail/unread?limit=${limit}`),
  getMessage: (accountId: string, messageId: string) =>
    apiFetch<MailMessageDetail>(`/mail/messages/${accountId}/${encodeURIComponent(messageId)}`),
  sendMessage: (input: MailSendInput) =>
    apiFetch<MailSent>('/mail/messages', { method: 'POST', body: JSON.stringify(input) }),
  reply: (message: MailMessage, body: string, replyAll: boolean) =>
    apiFetch<MailSent>(
      `/mail/messages/${message.account_id}/${encodeURIComponent(message.id)}/reply`,
      { method: 'POST', body: JSON.stringify({ body, reply_all: replyAll }) },
    ),
}
