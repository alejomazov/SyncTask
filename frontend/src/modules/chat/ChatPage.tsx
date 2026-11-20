import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import { Link } from 'react-router-dom'

import Icon from '../../components/Icon'
import { chatService } from '../../services/chatService'
import { settingsService } from '../../services/settingsService'
import type { AssistantAction } from '../../types/chat'
import type { Settings } from '../../types/settings'
import ActionCard from './ActionCard'
import AssistantMessage from './AssistantMessage'
import { chatStore, useChatStore, type Turn } from './chatStore'
import HistoryPanel from './HistoryPanel'
import { useSpeechRecognition } from './useSpeechRecognition'

export default function ChatPage() {
  const { turns, sending, activity } = useChatStore()
  const [settings, setSettings] = useState<Settings | null>(null)
  const [view, setView] = useState<'conversation' | 'history'>('conversation')
  const [input, setInput] = useState('')
  const [resolving, setResolving] = useState(false)
  const [pageError, setPageError] = useState<string | null>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const voice = useSpeechRecognition({
    // The transcript lands in the input so the user can review it before sending.
    onFinal: (text) => setInput((current) => (current.trim() ? `${current.trim()} ${text}` : text)),
  })

  useEffect(() => {
    // A reply may still be streaming from an earlier visit; the store keeps it and skips the reload.
    Promise.all([settingsService.get(), chatStore.load()])
      .then(([loadedSettings]) => setSettings(loadedSettings))
      .catch(() => setPageError('No se pudo cargar el chat.'))
  }, [])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: 'end' })
  }, [turns, activity, view])

  function send() {
    const message = input.trim()
    if (!message || sending) return
    voice.stop()
    setInput('')
    void chatStore.send(message)
  }

  async function resolveAction(turn: Turn, action: AssistantAction, confirm: boolean) {
    if (!turn.interactionId) return
    setResolving(true)
    try {
      const updated = confirm
        ? await chatService.confirmAction(turn.interactionId, action.id)
        : await chatService.discardAction(turn.interactionId, action.id)
      chatStore.updateTurn(turn.key, (current) => ({ ...current, actions: updated.actions }))
    } catch {
      setPageError('No se pudo resolver la acción. Recarga la página e inténtalo nuevamente.')
    } finally {
      setResolving(false)
    }
  }

  async function newConversation() {
    try {
      await chatService.resetConversation()
      chatStore.setTurns([])
    } catch {
      setPageError('No se pudo iniciar una nueva conversación.')
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault()
    send()
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      send()
    }
  }

  if (turns === null || settings === null) {
    return pageError ? (
      <p className="form-error" role="alert">
        {pageError}
      </p>
    ) : (
      <p className="page-loading">Cargando…</p>
    )
  }

  const keyConfigured = settings.assistant_ready
  const modelNames = Object.fromEntries(
    settings.available_models.map((model) => [model.id, model.name]),
  )

  return (
    <div className="chat">
      <div className="chat-header">
        <h1>Asistente</h1>
        <span className="chat-model">
          Modelo: <strong>{modelNames[settings.ai_model] ?? settings.ai_model}</strong>{' '}
          <Link to="/settings/ai">Cambiar</Link>
          {settings.custom_instructions && (
            <>
              {' · '}
              <Link to="/settings/ai">Instrucciones personalizadas activas</Link>
            </>
          )}
        </span>
        <button
          type="button"
          className="button-secondary"
          disabled={sending || turns.length === 0}
          onClick={() => void newConversation()}
        >
          Nueva conversación
        </button>
      </div>

      <div className="tabs" role="tablist">
        <button
          type="button"
          role="tab"
          aria-selected={view === 'conversation'}
          className={view === 'conversation' ? 'tab tab-active' : 'tab'}
          onClick={() => setView('conversation')}
        >
          Conversación
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={view === 'history'}
          className={view === 'history' ? 'tab tab-active' : 'tab'}
          onClick={() => setView('history')}
        >
          Historial
        </button>
      </div>

      {!keyConfigured && (
        <p className="notice">
          Para usar el asistente necesitas guardar tu clave de acceso para el modelo elegido.{' '}
          <Link to="/settings/ai">Ir a Configuración</Link>. El panel y las tareas siguen
          disponibles sin ella.
        </p>
      )}

      {pageError && (
        <p className="form-error" role="alert">
          {pageError}
        </p>
      )}

      {view === 'history' ? (
        <HistoryPanel modelNames={modelNames} />
      ) : (
        <>
          <div className="chat-messages" aria-live="polite">
            {turns.length === 0 && keyConfigured && (
              <p className="muted">
                Escribe una instrucción, por ejemplo: «¿Qué tengo esta semana?» o «Crea una tarea
                para enviar el informe el viernes a las 10».
              </p>
            )}
            {turns.map((turn) => (
              <div key={turn.key} className="chat-turn">
                <p className="chat-bubble chat-user">{turn.instruction}</p>
                {turn.response && <AssistantMessage text={turn.response} />}
                {turn.actions.map((action) => (
                  <ActionCard
                    key={action.id}
                    action={action}
                    enabled={!sending && !resolving}
                    onConfirm={() => void resolveAction(turn, action, true)}
                    onDiscard={() => void resolveAction(turn, action, false)}
                  />
                ))}
                {turn.error && (
                  <p className="form-error" role="alert">
                    {turn.error}
                  </p>
                )}
              </div>
            ))}
            {activity && <p className="chat-activity">{activity}</p>}
            <div ref={bottomRef} />
          </div>

          <form className="chat-form" onSubmit={handleSubmit}>
            <textarea
              rows={2}
              maxLength={4000}
              placeholder={
                voice.listening
                  ? 'Escuchando…'
                  : voice.supported
                    ? 'Escribe o dicta una instrucción…'
                    : 'Escribe una instrucción…'
              }
              aria-label="Instrucción para el asistente"
              disabled={!keyConfigured}
              value={voice.interim ? `${input}${input ? ' ' : ''}${voice.interim}` : input}
              readOnly={voice.listening}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
            />
            {voice.supported && (
              <button
                type="button"
                className={
                  voice.listening ? 'chat-mic chat-mic-active' : 'chat-mic button-secondary'
                }
                disabled={!keyConfigured || sending}
                aria-pressed={voice.listening}
                aria-label={voice.listening ? 'Detener dictado' : 'Dictar instrucción por voz'}
                title={voice.listening ? 'Detener dictado' : 'Dictar instrucción por voz'}
                onClick={voice.listening ? voice.stop : voice.start}
              >
                <Icon name="mic" />
              </button>
            )}
            <button type="submit" disabled={!keyConfigured || sending || !input.trim()}>
              {sending ? 'Enviando…' : 'Enviar'}
            </button>
          </form>
          {voice.error && (
            <p className="form-error" role="alert">
              {voice.error}
            </p>
          )}
        </>
      )}
    </div>
  )
}
