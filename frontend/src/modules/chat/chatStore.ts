import { useSyncExternalStore } from 'react'

import { chatService } from '../../services/chatService'
import type { AssistantAction, ChatErrorCode, ChatEvent, Interaction } from '../../types/chat'

/** One instruction and its reply, either loaded from the history or still streaming. */
export interface Turn {
  key: string
  interactionId: string | null
  instruction: string
  response: string
  actions: AssistantAction[]
  error: string | null
}

export interface ChatState {
  /** Turns of the current conversation; null until loaded from the server. */
  turns: Turn[] | null
  /** True while the assistant is still answering the last instruction. */
  sending: boolean
  /** Short note on what the assistant is doing right now, e.g. "Consultando tu agenda…". */
  activity: string | null
}

const ERROR_MESSAGES: Record<ChatErrorCode, string> = {
  invalid_key: 'El proveedor del modelo rechazó tu clave. Revísala en Configuración.',
  key_without_access: 'Tu clave no tiene acceso al modelo. Revísala en Configuración.',
  rate_limited:
    'Se alcanzó el límite de uso de tu cuenta con el proveedor del modelo. Inténtalo en unos minutos.',
  provider_rejected:
    'El proveedor del modelo no aceptó la solicitud. Revisa el estado y el saldo de tu cuenta.',
  provider_unavailable: 'El servicio del modelo no está disponible en este momento.',
}

const STATUS_MESSAGES: Record<string, string> = {
  list_tasks: 'Consultando tus tareas…',
  get_calendar_events: 'Consultando tu agenda…',
  list_emails: 'Consultando tus correos…',
  get_email: 'Leyendo el correo…',
}

export function toTurn(interaction: Interaction): Turn {
  return {
    key: interaction.id,
    interactionId: interaction.id,
    instruction: interaction.instruction,
    response: interaction.response,
    actions: interaction.actions,
    error: interaction.status === 'error' ? 'No se pudo completar esta instrucción.' : null,
  }
}

/*
 * The conversation lives outside the chat page so that a reply keeps streaming, and stays
 * visible, while the user moves to another section of the app and comes back.
 */
let state: ChatState = { turns: null, sending: false, activity: null }
const listeners = new Set<() => void>()

function setState(change: Partial<ChatState>) {
  state = { ...state, ...change }
  listeners.forEach((listener) => listener())
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

function updateTurn(key: string, change: (turn: Turn) => Turn) {
  setState({ turns: state.turns?.map((turn) => (turn.key === key ? change(turn) : turn)) ?? null })
}

export const chatStore = {
  getState: () => state,

  /** Loads the conversation from the server, unless a reply is still streaming. */
  async load() {
    if (state.sending) return
    const interactions = await chatService.listConversation()
    // A message may have been sent while the request was in flight; keep its live turn.
    if (!state.sending) setState({ turns: interactions.map(toTurn) })
  },

  setTurns(turns: Turn[]) {
    setState({ turns })
  },

  updateTurn,

  async send(message: string) {
    if (state.sending) return
    const key = `live-${Date.now()}`
    setState({
      turns: [
        ...(state.turns ?? []),
        { key, interactionId: null, instruction: message, response: '', actions: [], error: null },
      ],
      sending: true,
      activity: 'Pensando…',
    })

    function handleEvent(event: ChatEvent) {
      switch (event.type) {
        case 'text':
          setState({ activity: null })
          updateTurn(key, (turn) => ({ ...turn, response: turn.response + event.delta }))
          break
        case 'status':
          setState({ activity: STATUS_MESSAGES[event.tool] ?? 'Trabajando…' })
          break
        case 'action':
          setState({ activity: 'Pensando…' })
          updateTurn(key, (turn) => ({
            ...turn,
            interactionId: event.interaction_id,
            actions: [...turn.actions, event.action],
          }))
          break
        case 'error':
          updateTurn(key, (turn) => ({ ...turn, error: ERROR_MESSAGES[event.code] }))
          break
        case 'done':
          updateTurn(key, (turn) => ({ ...turn, interactionId: event.interaction_id }))
          break
      }
    }

    try {
      await chatService.sendMessage(message, handleEvent)
    } catch {
      updateTurn(key, (turn) => ({
        ...turn,
        error: 'Se perdió la conexión con el servidor. Inténtalo nuevamente.',
      }))
    } finally {
      setState({ sending: false, activity: null })
    }
  },

  /** Forgets the conversation, e.g. when the session ends. */
  reset() {
    setState({ turns: null, sending: false, activity: null })
  },
}

export function useChatStore(): ChatState {
  return useSyncExternalStore(subscribe, chatStore.getState)
}
