import { useState, type FormEvent } from 'react'

import { ApiError } from '../../services/apiClient'
import type { CalendarAccountResult, CalendarEventInput } from '../../types/calendar'
import { calendarAppLabel } from '../connections/labels'

const MAX_TITLE_LENGTH = 200
const HOUR_MS = 3_600_000

const ERROR_MESSAGES: Record<string, string> = {
  missing_permission: 'La cuenta no tiene permiso para crear eventos. Dalo en Conexiones.',
  needs_reauth: 'La cuenta requiere reconexión. Reconéctala en Conexiones.',
  provider_unavailable: 'El calendario no está disponible en este momento. Inténtalo más tarde.',
}

/** Formats a date as the value of a datetime-local input (local time). */
function toLocalInputValue(date: Date): string {
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60_000)
  return local.toISOString().slice(0, 16)
}

/** The next full hour, as a starting point the user will usually adjust. */
function nextHour(): Date {
  const date = new Date()
  date.setHours(date.getHours() + 1, 0, 0, 0)
  return date
}

interface EventFormProps {
  /** Accounts the event can be created in; at least one. */
  accounts: CalendarAccountResult[]
  onSubmit: (input: CalendarEventInput) => Promise<void>
  onCancel: () => void
}

export default function EventForm({ accounts, onSubmit, onCancel }: EventFormProps) {
  const [title, setTitle] = useState('')
  const [allDay, setAllDay] = useState(false)
  const [start, setStart] = useState(() => toLocalInputValue(nextHour()))
  const [end, setEnd] = useState(() => toLocalInputValue(new Date(nextHour().getTime() + HOUR_MS)))
  const [startDate, setStartDate] = useState(() => toLocalInputValue(new Date()).slice(0, 10))
  const [endDate, setEndDate] = useState('')
  const [location, setLocation] = useState('')
  const [description, setDescription] = useState('')
  const [accountId, setAccountId] = useState(accounts[0].account_id)
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  /** Moves the end along with the start, keeping the duration. */
  function changeStart(value: string) {
    const duration = new Date(end).getTime() - new Date(start).getTime()
    setStart(value)
    if (value && duration > 0) {
      setEnd(toLocalInputValue(new Date(new Date(value).getTime() + duration)))
    }
  }

  function validate(): string | null {
    if (!title.trim()) return 'El evento necesita un título.'
    if (allDay) {
      if (!startDate) return 'Indica el día del evento.'
      if (endDate && endDate < startDate) return 'El último día no puede ser anterior al primero.'
      return null
    }
    if (!start || !end) return 'Indica el inicio y el término del evento.'
    if (new Date(end) <= new Date(start)) return 'El término debe ser posterior al inicio.'
    return null
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault()
    const problem = validate()
    if (problem) {
      setError(problem)
      return
    }
    setError(null)
    setSubmitting(true)
    try {
      await onSubmit({
        account_id: accountId,
        title: title.trim(),
        description: description.trim() || null,
        location: location.trim() || null,
        all_day: allDay,
        ...(allDay
          ? { start_date: startDate, end_date: endDate || null }
          : { start: new Date(start).toISOString(), end: new Date(end).toISOString() }),
      })
    } catch (err) {
      setError(
        (err instanceof ApiError && ERROR_MESSAGES[err.message]) || 'No se pudo crear el evento.',
      )
      setSubmitting(false)
    }
  }

  return (
    <form className="task-form event-form" onSubmit={handleSubmit}>
      <input
        type="text"
        placeholder="Título del evento"
        aria-label="Título del evento"
        maxLength={MAX_TITLE_LENGTH}
        value={title}
        autoFocus
        onChange={(e) => setTitle(e.target.value)}
      />
      <label className="event-form-check">
        <input type="checkbox" checked={allDay} onChange={(e) => setAllDay(e.target.checked)} />
        Todo el día
      </label>
      <div className="event-form-fields">
        {allDay ? (
          <>
            <label>
              Primer día
              <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
            </label>
            <label>
              Último día (opcional)
              <input
                type="date"
                min={startDate}
                value={endDate}
                onChange={(e) => setEndDate(e.target.value)}
              />
            </label>
          </>
        ) : (
          <>
            <label>
              Inicio
              <input
                type="datetime-local"
                value={start}
                onChange={(e) => changeStart(e.target.value)}
              />
            </label>
            <label>
              Término
              <input
                type="datetime-local"
                min={start}
                value={end}
                onChange={(e) => setEnd(e.target.value)}
              />
            </label>
          </>
        )}
        {accounts.length > 1 && (
          <label>
            Calendario
            <select value={accountId} onChange={(e) => setAccountId(e.target.value)}>
              {accounts.map((account) => (
                <option key={account.account_id} value={account.account_id}>
                  {account.account_email}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      <input
        type="text"
        placeholder="Lugar o enlace (opcional)"
        aria-label="Lugar"
        maxLength={300}
        value={location}
        onChange={(e) => setLocation(e.target.value)}
      />
      <textarea
        placeholder="Descripción (opcional)"
        aria-label="Descripción"
        rows={2}
        maxLength={2000}
        value={description}
        onChange={(e) => setDescription(e.target.value)}
      />
      <div className="task-form-row">
        <span className="muted">
          Se crea en{' '}
          {accounts.length === 1
            ? `${calendarAppLabel(accounts[0].provider)} (${accounts[0].account_email})`
            : 'el calendario elegido'}
          , sin invitados.
        </span>
        <span className="task-form-actions">
          <button type="button" className="button-secondary" onClick={onCancel}>
            Cancelar
          </button>
          <button type="submit" disabled={submitting}>
            Crear evento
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
