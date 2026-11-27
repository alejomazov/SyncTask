import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { ApiError } from '../../services/apiClient'
import { connectionsService } from '../../services/connectionsService'
import type { ConnectedAccount } from '../../types/connections'
import { type Provider, providerLabel, STATUS_LABELS } from './labels'

const PROVIDERS: Provider[] = ['google', 'microsoft']

function resultMessage(provider: Provider, result: string): { text: string; ok: boolean } {
  const name = providerLabel(provider)
  switch (result) {
    case 'connected':
      return { text: `La cuenta de ${name} quedó conectada.`, ok: true }
    case 'denied':
      return {
        text: 'No se conectó la cuenta: es necesario autorizar el acceso al calendario.',
        ok: false,
      }
    case 'session_expired':
      return {
        text: 'Tu sesión expiró durante la autorización. Inténtalo nuevamente.',
        ok: false,
      }
    default:
      return { text: `No se pudo conectar la cuenta de ${name}. Inténtalo nuevamente.`, ok: false }
  }
}

/** Permissions the account was connected without; one authorization grants all of them. */
function missingPermissions(account: ConnectedAccount): string[] {
  const missing = []
  if (!account.mail_enabled) missing.push('de correo')
  if (!account.mail_send_enabled) missing.push('para enviar correo')
  if (!account.calendar_write_enabled) missing.push('para crear eventos')
  return missing
}

export default function ConnectionsPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [accounts, setAccounts] = useState<ConnectedAccount[] | null>(null)
  const [message, setMessage] = useState<{ text: string; ok: boolean } | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      setAccounts(await connectionsService.list())
    } catch {
      setMessage({ text: 'No se pudieron cargar las cuentas conectadas.', ok: false })
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // The provider sends the browser back here with the outcome in the query string,
  // for example ?microsoft=connected.
  useEffect(() => {
    const provider = PROVIDERS.find((p) => searchParams.get(p) !== null)
    if (provider === undefined) return
    setMessage(resultMessage(provider, searchParams.get(provider) ?? 'error'))
    setSearchParams({}, { replace: true })
  }, [searchParams, setSearchParams])

  async function connect(provider: Provider) {
    const name = providerLabel(provider)
    setBusy(true)
    setMessage(null)
    try {
      window.location.assign(await connectionsService.authorizationUrl(provider))
    } catch (err) {
      setBusy(false)
      setMessage({
        text:
          err instanceof ApiError && err.status === 503
            ? `La integración con ${name} aún no está configurada en el servidor.`
            : `No se pudo iniciar la conexión con ${name}.`,
        ok: false,
      })
    }
  }

  function reconnect(account: ConnectedAccount) {
    void connect(account.provider === 'microsoft' ? 'microsoft' : 'google')
  }

  async function disconnect(account: ConnectedAccount) {
    const confirmed = window.confirm(
      `¿Seguro que quieres desconectar ${account.account_email}? SyncTask dejará de tener acceso a esa cuenta.`,
    )
    if (!confirmed) return

    setBusy(true)
    try {
      await connectionsService.disconnect(account.id)
      setMessage({ text: `Se desconectó ${account.account_email}.`, ok: true })
      await load()
    } catch {
      setMessage({ text: 'No se pudo desconectar la cuenta.', ok: false })
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <h1>Cuentas conectadas</h1>
      <p className="muted">
        Conecta tus cuentas de Google (Google Calendar y Gmail) y de Microsoft (Outlook) para ver tu
        agenda y tus correos en el panel. SyncTask solicita permiso para leer tu calendario y tu
        correo, crear y editar eventos, responder invitaciones y enviar correos; nunca envía nada
        sin que lo pidas y nunca conoce tu contraseña.
      </p>

      <div className="toolbar">
        <button type="button" disabled={busy} onClick={() => void connect('google')}>
          Conectar cuenta de Google
        </button>
        <button type="button" disabled={busy} onClick={() => void connect('microsoft')}>
          Conectar cuenta de Microsoft
        </button>
      </div>

      {message && (
        <p
          className={message.ok ? 'form-success' : 'form-error'}
          role={message.ok ? 'status' : 'alert'}
        >
          {message.text}
        </p>
      )}

      {accounts === null ? (
        <p className="page-loading">Cargando…</p>
      ) : accounts.length === 0 ? (
        <p className="notice">Aún no tienes cuentas conectadas.</p>
      ) : (
        <table className="data-table">
          <thead>
            <tr>
              <th>Proveedor</th>
              <th>Cuenta</th>
              <th>Estado</th>
              <th aria-label="Acciones" />
            </tr>
          </thead>
          <tbody>
            {accounts.map((account) => (
              <tr key={account.id}>
                <td>{providerLabel(account.provider)}</td>
                <td>{account.account_email}</td>
                <td>
                  <span
                    className={account.status === 'active' ? 'badge badge-ok' : 'badge badge-off'}
                  >
                    {STATUS_LABELS[account.status]}
                  </span>
                  {account.status === 'active' &&
                    missingPermissions(account).map((permission) => (
                      <span key={permission}>
                        {' '}
                        <span className="badge badge-off">Falta permiso {permission}</span>
                      </span>
                    ))}
                </td>
                <td className="cell-actions">
                  {account.status === 'needs_reauth' ? (
                    <button type="button" disabled={busy} onClick={() => reconnect(account)}>
                      Reconectar
                    </button>
                  ) : (
                    missingPermissions(account).length > 0 && (
                      <button type="button" disabled={busy} onClick={() => reconnect(account)}>
                        {missingPermissions(account).length > 1
                          ? 'Dar permisos que faltan'
                          : `Dar permiso ${missingPermissions(account)[0]}`}
                      </button>
                    )
                  )}{' '}
                  <button
                    type="button"
                    className="button-secondary"
                    disabled={busy}
                    onClick={() => void disconnect(account)}
                  >
                    Desconectar
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  )
}
