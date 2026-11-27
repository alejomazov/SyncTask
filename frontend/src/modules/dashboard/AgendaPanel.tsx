import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { calendarService } from '../../services/calendarService'
import { calendarAppLabel } from '../connections/labels'
import type {
  CalendarEvent,
  CalendarEventInput,
  CalendarEventsResponse,
} from '../../types/calendar'
import EventForm from './EventForm'

const DAYS_AHEAD = 7

const dayFormat = new Intl.DateTimeFormat('es-CL', {
  weekday: 'long',
  day: 'numeric',
  month: 'long',
})
const timeFormat = new Intl.DateTimeFormat('es-CL', {
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
})

/** Parses the start of an event in the user's local time zone. */
function startDate(event: CalendarEvent): Date {
  // A bare ISO date would be parsed as UTC and could shift to the previous local day.
  return new Date(event.all_day ? `${event.start}T00:00:00` : event.start)
}

function dayKey(date: Date): string {
  return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`
}

function groupByDay(events: CalendarEvent[]): { label: string; events: CalendarEvent[] }[] {
  const groups = new Map<string, { label: string; events: CalendarEvent[] }>()
  for (const event of events) {
    const date = startDate(event)
    const key = dayKey(date)
    if (!groups.has(key)) groups.set(key, { label: dayFormat.format(date), events: [] })
    groups.get(key)!.events.push(event)
  }
  return [...groups.values()]
}

function timeRange(event: CalendarEvent): string {
  if (event.all_day) return 'Todo el día'
  return `${timeFormat.format(new Date(event.start))} – ${timeFormat.format(new Date(event.end))}`
}

/** Whether the event starts within the days listed in the panel. */
function isWithinRange(event: CalendarEvent): boolean {
  const from = new Date()
  from.setHours(0, 0, 0, 0)
  const to = new Date(from)
  to.setDate(to.getDate() + DAYS_AHEAD)
  const start = startDate(event)
  return start >= from && start < to
}

export default function AgendaPanel() {
  const [data, setData] = useState<CalendarEventsResponse | null>(null)
  const [failed, setFailed] = useState(false)
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<CalendarEvent | null>(null)

  const load = useCallback(async () => {
    const from = new Date()
    from.setHours(0, 0, 0, 0)
    const to = new Date(from)
    to.setDate(to.getDate() + DAYS_AHEAD)
    try {
      setData(await calendarService.listEvents(from, to))
      setFailed(false)
    } catch {
      setFailed(true)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  async function createEvent(input: CalendarEventInput) {
    const event = await calendarService.createEvent(input)
    setCreating(false)
    setCreated(event)
    await load()
  }

  const activeAccounts = data?.accounts.filter((account) => account.status === 'active') ?? []
  const writableAccounts = activeAccounts.filter((account) => account.write_enabled)

  return (
    <section className="panel">
      <div className="panel-heading">
        <h2>Próximos {DAYS_AHEAD} días</h2>
        {writableAccounts.length > 0 && !creating && (
          <button
            type="button"
            onClick={() => {
              setCreated(null)
              setCreating(true)
            }}
          >
            Nuevo evento
          </button>
        )}
      </div>

      {activeAccounts.length > 0 && writableAccounts.length === 0 && (
        <p className="notice">
          Para crear eventos desde SyncTask falta un permiso.{' '}
          <Link to="/connections">Dalo en Conexiones</Link>.
        </p>
      )}

      {creating && (
        <EventForm
          accounts={writableAccounts}
          onSubmit={createEvent}
          onCancel={() => setCreating(false)}
        />
      )}

      {created && (
        <p className="form-success" role="status">
          Se creó «{created.title}» en el calendario de {created.account_email}.
          {isWithinRange(created)
            ? ''
            : ' Queda fuera de los próximos días que muestra esta lista.'}
          {created.html_link && (
            <>
              {' '}
              <a href={created.html_link} target="_blank" rel="noreferrer">
                Abrir en {calendarAppLabel(created.provider)}
              </a>
            </>
          )}
        </p>
      )}

      {failed && (
        <p className="form-error" role="alert">
          No se pudo cargar la agenda.
        </p>
      )}
      {!failed && data === null && <p className="page-loading">Cargando…</p>}

      {data !== null && data.accounts.length === 0 && (
        <p className="muted">
          Aún no tienes cuentas conectadas.{' '}
          <Link to="/connections">Conecta tu cuenta de Google o de Microsoft</Link> para ver tu
          agenda.
        </p>
      )}

      {data?.accounts
        .filter((account) => account.error !== null)
        .map((account) => (
          <p key={account.account_id} className="form-error" role="alert">
            {account.error === 'needs_reauth' ? (
              <>
                La cuenta {account.account_email} requiere reconexión.{' '}
                <Link to="/connections">Reconectar</Link>
              </>
            ) : (
              <>No se pudo consultar el calendario de {account.account_email} en este momento.</>
            )}
          </p>
        ))}

      {data !== null && data.accounts.length > 0 && data.events.length === 0 && (
        <p className="muted">No hay eventos en este período.</p>
      )}

      {data !== null &&
        groupByDay(data.events).map((group) => (
          <div key={group.label} className="agenda-day">
            <h3>{group.label}</h3>
            <ul>
              {group.events.map((event) => (
                <li key={`${event.account_id}-${event.id}`}>
                  <span className="agenda-time">{timeRange(event)}</span>
                  <span className="agenda-info">
                    {event.html_link ? (
                      <a href={event.html_link} target="_blank" rel="noreferrer">
                        {event.title}
                      </a>
                    ) : (
                      event.title
                    )}
                    <span className="muted">
                      {event.location ? `${event.location} · ` : ''}
                      {event.account_email}
                    </span>
                  </span>
                </li>
              ))}
            </ul>
          </div>
        ))}
    </section>
  )
}
