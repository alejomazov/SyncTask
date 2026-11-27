import { useState, type FormEvent } from 'react'

import { ApiError } from '../../services/apiClient'
import { mailService } from '../../services/mailService'
import type { MailAccountResult, MailMessage, MailSent } from '../../types/mail'

const MAX_RECIPIENTS = 10
const MAX_BODY_LENGTH = 20_000
const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

const ERROR_MESSAGES: Record<string, string> = {
  missing_permission: 'La cuenta no tiene permiso para enviar correo. Dalo en Conexiones.',
  needs_reauth: 'La cuenta requiere reconexión. Reconéctala en Conexiones.',
  send_limit_reached: 'Alcanzaste el límite de correos por hora. Inténtalo más tarde.',
  message_not_found: 'El correo ya no existe en la bandeja.',
  no_recipients: 'El correo no tiene una dirección a la que responder.',
  provider_unavailable: 'El correo no está disponible en este momento. Inténtalo más tarde.',
}

function errorMessage(err: unknown): string {
  return (err instanceof ApiError && ERROR_MESSAGES[err.message]) || 'No se pudo enviar el correo.'
}

/** Splits a list of addresses written with commas, semicolons or spaces. */
function parseAddresses(value: string): string[] {
  return value
    .split(/[\s,;]+/)
    .map((address) => address.trim())
    .filter(Boolean)
}

/** A sentence saying who an email went to, shown once it is sent. */
export function sentLabel(sent: MailSent): string {
  const copy = sent.cc.length > 0 ? ` (cc: ${sent.cc.join(', ')})` : ''
  return `Se envió «${sent.subject}» a ${sent.to.join(', ')}${copy} desde ${sent.account_email}.`
}

interface ComposeFormProps {
  /** Accounts that can send mail; at least one. */
  accounts: MailAccountResult[]
  onSent: (sent: MailSent) => void
  onCancel: () => void
}

export function ComposeForm({ accounts, onSent, onCancel }: ComposeFormProps) {
  const [accountId, setAccountId] = useState(accounts[0].account_id)
  const [to, setTo] = useState('')
  const [cc, setCc] = useState('')
  const [subject, setSubject] = useState('')
  const [body, setBody] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [sending, setSending] = useState(false)

  function validate(toList: string[], ccList: string[]): string | null {
    if (toList.length === 0) return 'Indica al menos un destinatario.'
    const invalid = [...toList, ...ccList].find((address) => !EMAIL_PATTERN.test(address))
    if (invalid) return `«${invalid}» no es una dirección de correo válida.`
    if (toList.length + ccList.length > MAX_RECIPIENTS)
      return `Un correo puede tener como máximo ${MAX_RECIPIENTS} destinatarios.`
    if (!subject.trim()) return 'El correo necesita un asunto.'
    if (!body.trim()) return 'El correo no tiene texto.'
    return null
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    const toList = parseAddresses(to)
    const ccList = parseAddresses(cc)
    const problem = validate(toList, ccList)
    if (problem) {
      setError(problem)
      return
    }
    setError(null)
    setSending(true)
    try {
      onSent(
        await mailService.sendMessage({
          account_id: accountId,
          to: toList,
          cc: ccList,
          subject: subject.trim(),
          body: body.trim(),
        }),
      )
    } catch (err) {
      setError(errorMessage(err))
      setSending(false)
    }
  }

  return (
    <form className="task-form event-form" onSubmit={handleSubmit}>
      <div className="event-form-fields">
        {accounts.length > 1 && (
          <label>
            Desde
            <select value={accountId} onChange={(e) => setAccountId(e.target.value)}>
              {accounts.map((account) => (
                <option key={account.account_id} value={account.account_id}>
                  {account.account_email}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          Para
          <input
            type="text"
            placeholder="nombre@ejemplo.com"
            value={to}
            autoFocus
            onChange={(e) => setTo(e.target.value)}
          />
        </label>
        <label>
          Cc (opcional)
          <input type="text" value={cc} onChange={(e) => setCc(e.target.value)} />
        </label>
      </div>
      <input
        type="text"
        placeholder="Asunto"
        aria-label="Asunto"
        maxLength={300}
        value={subject}
        onChange={(e) => setSubject(e.target.value)}
      />
      <textarea
        placeholder="Escribe tu mensaje"
        aria-label="Mensaje"
        rows={6}
        maxLength={MAX_BODY_LENGTH}
        value={body}
        onChange={(e) => setBody(e.target.value)}
      />
      <div className="task-form-row">
        <span className="muted">
          {accounts.length === 1
            ? `Se envía desde ${accounts[0].account_email}, como texto sin adjuntos.`
            : 'Se envía como texto, sin adjuntos.'}
        </span>
        <span className="task-form-actions">
          <button type="button" className="button-secondary" onClick={onCancel}>
            Cancelar
          </button>
          <button type="submit" disabled={sending}>
            {sending ? 'Enviando…' : 'Enviar'}
          </button>
        </span>
      </div>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </form>
  )
}

interface ReplyFormProps {
  message: MailMessage
  replyAll: boolean
  onSent: (sent: MailSent) => void
  onCancel: () => void
}

export function ReplyForm({ message, replyAll, onSent, onCancel }: ReplyFormProps) {
  const [body, setBody] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [sending, setSending] = useState(false)

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    if (!body.trim()) {
      setError('La respuesta no tiene texto.')
      return
    }
    setError(null)
    setSending(true)
    try {
      onSent(await mailService.reply(message, body.trim(), replyAll))
    } catch (err) {
      setError(errorMessage(err))
      setSending(false)
    }
  }

  return (
    <form className="task-form mail-reply" onSubmit={handleSubmit}>
      <textarea
        placeholder={
          replyAll
            ? 'Respuesta para todos los participantes'
            : `Respuesta para ${message.sender_name || message.sender_email}`
        }
        aria-label="Respuesta"
        rows={5}
        maxLength={MAX_BODY_LENGTH}
        value={body}
        autoFocus
        onChange={(e) => setBody(e.target.value)}
      />
      <div className="task-form-row">
        <span className="muted">
          {replyAll
            ? 'Se responde al remitente y a los demás destinatarios, en la misma conversación.'
            : 'Se responde al remitente, en la misma conversación.'}
        </span>
        <span className="task-form-actions">
          <button type="button" className="button-secondary" onClick={onCancel}>
            Cancelar
          </button>
          <button type="submit" disabled={sending}>
            {sending ? 'Enviando…' : 'Enviar respuesta'}
          </button>
        </span>
      </div>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </form>
  )
}
