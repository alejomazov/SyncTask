import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { ApiError } from '../../services/apiClient'
import { calendarService } from '../../services/calendarService'
import { calendarAppLabel } from '../connections/labels'
import type {
  CalendarAccountResult,
  CalendarEvent,
  CalendarEventInput,
  CalendarEventsResponse,
  InvitationResponse,
  ResponseChoice,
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

const RESPONSE_LABELS: Record<InvitationResponse, string> = {
  needs_action: 'Invitación sin responder',
  accepted: 'Aceptaste',
  declined: 'Rechazaste',
  tentative: 'Respondiste «quizás»',
}

const RESPONSE_DONE: Record<ResponseChoice, string> = {
  accepted: 'Aceptaste',
  declined: 'Rechazaste',
  tentative: 'Respondiste «quizás» a',
}

const RESPONSE_BUTTONS: { response: ResponseChoice; label: string }[] = [
  { response: 'accepted', label: 'Aceptar' },
  { response: 'tentative', label: 'Quizás' },
  { response: 'declined', label: 'Rechazar' },
]

const ACTION_ERRORS: Record<string, string> = {
  missing_permission: 'La cuenta no tiene permiso para responder. Dalo en Conexiones.',
  needs_reauth: 'La cuenta requiere reconexión. Reconéctala en Conexiones.',
  not_invited: 'No estás invitado a este evento.',
  event_not_found: 'El evento ya no existe en el calendario.',
}

function eventKey(event: CalendarEvent): string {
  return `${event.account_id}-${event.id}`
}

function guestsLabel(count: number): string {
  return count === 1 ? '1 invitado' : `${count} invitados`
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
  const [editing, setEditing] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [notice, setNotice] = useState<{ text: string; ok: boolean } | null>(null)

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

  async function updateEvent(event: CalendarEvent, input: CalendarEventInput) {
    const { title, location, all_day, start, end, start_date, end_date } = input
    const updated = await calendarService.updateEvent(event, {
      title,
      // An empty place removes it.
      location: location ?? '',
      all_day,
      ...(all_day ? { start_date, end_date } : { start, end }),
    })
    setEditing(null)
    setNotice({
      text:
        event.guest_count > 0
          ? `Se guardó «${updated.title}» y se avisó a ${guestsLabel(event.guest_count)}.`
          : `Se guardó «${updated.title}».`,
      ok: true,
    })
    await load()
  }

  async function respond(event: CalendarEvent, response: ResponseChoice) {
    const key = eventKey(event)
    setBusy(key)
    setNotice(null)
    try {
      await calendarService.respond(event, response)
      setNotice({
        text: `${RESPONSE_DONE[response]} la invitación a «${event.title}»; ${
          event.organizer_email ?? 'el organizador'
        } recibirá tu respuesta.`,
        ok: true,
      })
      await load()
    } catch (err) {
      setNotice({
        text:
          (err instanceof ApiError && ACTION_ERRORS[err.message]) ||
          'No se pudo responder la invitación.',
        ok: false,
      })
    } finally {
      setBusy(null)
    }
  }

  const activeAccounts = data?.accounts.filter((account) => account.status === 'active') ?? []
  const writableAccounts = activeAccounts.filter((account) => account.write_enabled)
  const writable = new Map<string, CalendarAccountResult>(
    writableAccounts.map((account) => [account.account_id, account]),
  )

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

      {notice && (
        <p
          className={notice.ok ? 'form-success' : 'form-error'}
          role={notice.ok ? 'status' : 'alert'}
        >
          {notice.text}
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
              {group.events.map((event) => {
                const key = eventKey(event)
                const account = writable.get(event.account_id)
                if (editing === key && account) {
                  return (
                    <li key={key} className="agenda-editing">
                      <EventForm
                        accounts={[account]}
                        event={event}
                        onSubmit={(input) => updateEvent(event, input)}
                        onCancel={() => setEditing(null)}
                      />
                    </li>
                  )
                }
                return (
                  <li key={key}>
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
                        {event.is_organizer && event.guest_count > 0
                          ? ` · ${guestsLabel(event.guest_count)}`
                          : ''}
                        {!event.is_organizer && event.organizer_email
                          ? ` · organiza ${event.organizer_email}`
                          : ''}
                      </span>
                      {event.my_response !== null && (
                        <span className="agenda-actions">
                          <span
                            className={
                              event.my_response === 'needs_action' ? 'badge badge-warn' : 'badge'
                            }
                          >
                            {RESPONSE_LABELS[event.my_response]}
                          </span>
                          {account &&
                            RESPONSE_BUTTONS.filter((b) => b.response !== event.my_response).map(
                              (button) => (
                                <button
                                  key={button.response}
                                  type="button"
                                  className="button-small button-secondary"
                                  disabled={busy !== null}
                                  onClick={() => void respond(event, button.response)}
                                >
                                  {button.label}
                                </button>
                              ),
                            )}
                        </span>
                      )}
                      {event.editable && account && (
                        <span className="agenda-actions">
                          <button
                            type="button"
                            className="button-small button-secondary"
                            onClick={() => {
                              setNotice(null)
                              setEditing(key)
                            }}
                          >
                            Editar
                          </button>
                        </span>
                      )}
                    </span>
                  </li>
                )
              })}
            </ul>
          </div>
        ))}
    </section>
  )
}
