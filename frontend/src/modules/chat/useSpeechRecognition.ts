import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * Minimal typing for the Web Speech API recogniser. TypeScript's DOM library ships the event
 * types but not the recogniser itself, and Chrome and Safari still expose it with a prefix.
 */
interface Recognizer extends EventTarget {
  lang: string
  continuous: boolean
  interimResults: boolean
  start(): void
  stop(): void
  abort(): void
  onresult: ((event: SpeechRecognitionEvent) => void) | null
  onerror: ((event: SpeechRecognitionErrorEvent) => void) | null
  onend: (() => void) | null
}

type RecognizerConstructor = new () => Recognizer

function findRecognizer(): RecognizerConstructor | null {
  if (typeof window === 'undefined') return null
  const scope = window as unknown as {
    SpeechRecognition?: RecognizerConstructor
    webkitSpeechRecognition?: RecognizerConstructor
  }
  return scope.SpeechRecognition ?? scope.webkitSpeechRecognition ?? null
}

const ERROR_MESSAGES: Partial<Record<SpeechRecognitionErrorCode, string>> = {
  'not-allowed': 'No hay permiso para usar el micrófono. Habilítalo en tu navegador.',
  'service-not-allowed': 'El navegador no permite el reconocimiento de voz en esta página.',
  'audio-capture': 'No se detectó un micrófono.',
  'no-speech': 'No se escuchó ninguna instrucción. Inténtalo nuevamente.',
  network: 'El reconocimiento de voz necesita conexión a internet.',
  'language-not-supported': 'El navegador no reconoce voz en español.',
}

interface Options {
  /** Called with the final transcript once the user stops speaking. */
  onFinal: (text: string) => void
  lang?: string
}

/**
 * Turns speech into text in the browser (RF10). The transcript is only text: it goes through the
 * same chat flow, validation and execution mode as a typed instruction.
 */
export function useSpeechRecognition({ onFinal, lang = 'es-CL' }: Options) {
  const [Recognizer] = useState(findRecognizer)
  const [listening, setListening] = useState(false)
  const [interim, setInterim] = useState('')
  const [error, setError] = useState<string | null>(null)
  const recognizerRef = useRef<Recognizer | null>(null)
  const onFinalRef = useRef(onFinal)

  useEffect(() => {
    onFinalRef.current = onFinal
  }, [onFinal])

  useEffect(() => () => recognizerRef.current?.abort(), [])

  const start = useCallback(() => {
    if (!Recognizer || recognizerRef.current) return
    const recognizer = new Recognizer()
    recognizer.lang = lang
    recognizer.continuous = false
    recognizer.interimResults = true

    recognizer.onresult = (event) => {
      let finalText = ''
      let interimText = ''
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i]
        if (result.isFinal) finalText += result[0].transcript
        else interimText += result[0].transcript
      }
      setInterim(interimText)
      if (finalText.trim()) onFinalRef.current(finalText.trim())
    }
    recognizer.onerror = (event) => {
      if (event.error !== 'aborted') {
        setError(ERROR_MESSAGES[event.error] ?? 'No se pudo reconocer la voz.')
      }
    }
    recognizer.onend = () => {
      recognizerRef.current = null
      setListening(false)
      setInterim('')
    }

    recognizerRef.current = recognizer
    setError(null)
    setListening(true)
    try {
      recognizer.start()
    } catch {
      recognizerRef.current = null
      setListening(false)
      setError('No se pudo iniciar el reconocimiento de voz.')
    }
  }, [Recognizer, lang])

  const stop = useCallback(() => {
    recognizerRef.current?.stop()
  }, [])

  return { supported: Recognizer !== null, listening, interim, error, start, stop }
}
