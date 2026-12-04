import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { ApiClientError } from '@/api/client'
import { discardImportDraft, getImportGenerationOptions, importDocument, shortenDocument } from '@/api/documents'
import { cancelTask, streamTaskProgress, type TaskProgressCursor } from '@/api/tasks'
import { useDesktopCloseGuard } from '@/desktop/close'
import { isGeminiCredentialError } from '@/i18n/errors'
import { createImportSession, isImportTerminal, reduceImportSession, type ImportSession, type ImportSessionAction, type ImportSessionActions } from './import-session'

import { ImportDialog } from './ImportDialog'
import { ShorteningDialog } from './ShorteningDialog'
import {
  generationInstructionsValid, importFileProblem, isJsonImportFile, normalizeShorteningTitle, parseDurationMinutes,
  shorteningSourceProblem,
  type GenerationComposer, type GenerationOperation,
} from './generation-input'

const ImportContext = createContext<{ session: ImportSession; actions: ImportSessionActions } | undefined>(undefined)
export function ImportSessionProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState(createImportSession)
  const [composer, setComposerState] = useState<GenerationComposer>()
  const composerRef = useRef<GenerationComposer | undefined>(undefined)
  const setComposer = useCallback((input: GenerationComposer | undefined) => {
    composerRef.current = input
    setComposerState(input)
  }, [])
  // 同じイベント内の開始・consumeも直列化する。本文の編集ストアは持たない。
  const state = useRef(session)
  const generation = useRef(0)
  const controller = useRef<AbortController | undefined>(undefined)
  const cursor = useRef<TaskProgressCursor>({ deliveredEventIds: new Set() })
  const cancelInFlight = useRef(new Set<string>())
  const mounted = useRef(true)
  const dispatch = useCallback((action: ImportSessionAction) => {
    if (!mounted.current) return
    state.current = reduceImportSession(state.current, action)
    setSession(state.current)
  }, [])
  useEffect(() => {
    mounted.current = true
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- 最新の購読をunmount時に中断する。
    return () => { mounted.current = false; generation.current++; controller.current?.abort() }
  }, [])
  const subscribe = useCallback(async (operationId: string, taskId: string) => {
    controller.current?.abort()
    const active = ++generation.current
    const abort = new AbortController()
    controller.current = abort
    const deliver = (action: ImportSessionAction) => { if (active === generation.current && !abort.signal.aborted) dispatch(action) }
    try {
      await streamTaskProgress(taskId, {
        onProgress: (progress) => deliver({ type: 'progress', operationId, progress }),
        onCompleted: (event) => deliver({ type: 'completed', operationId, event, finishedAt: Date.now() }),
        onError: (event) => deliver({ type: 'taskFailed', operationId, failure: { kind: 'task', event }, finishedAt: Date.now() }),
        onCancelled: () => deliver({ type: 'cancelled', operationId, finishedAt: Date.now() }),
      }, undefined, abort.signal, cursor.current)
    } catch (error) {
      deliver({ type: 'disconnected', operationId, failure: { kind: 'transport', code: error instanceof ApiClientError ? error.code : 'SSE_DISCONNECTED' } })
    }
  }, [dispatch])
  const sendCancel = useCallback(async (operationId: string, taskId: string) => {
    if (state.current.operationId !== operationId || cancelInFlight.current.has(operationId) || isImportTerminal(state.current)) return
    cancelInFlight.current.add(operationId)
    try { await cancelTask(taskId) } catch (error) {
      // 409は追跡中のSSEが確定した終端を採用する。
      if (!(error instanceof ApiClientError && error.status === 409)) dispatch({ type: 'cancelRejected', operationId })
    } finally { cancelInFlight.current.delete(operationId) }
  }, [dispatch])
  const begin = useCallback(async (
    request: () => Promise<{ task_id: string }>, operation: GenerationOperation, limitMinutes?: number,
  ) => {
    if (state.current.phase !== 'idle' || composerRef.current) return
    const operationId = crypto.randomUUID()
    dispatch({ type: 'start', operationId, startedAt: Date.now(), operation, limitMinutes })
    cursor.current = { deliveredEventIds: new Set() }
    try {
      const accepted = await request()
      if (!mounted.current || state.current.operationId !== operationId) return
      dispatch({ type: 'accepted', operationId, taskId: accepted.task_id })
      void subscribe(operationId, accepted.task_id)
      if (state.current.cancelIntent) await sendCancel(operationId, accepted.task_id)
    } catch (error) {
      const knownRejected = error instanceof ApiClientError
        && (isGeminiCredentialError(error.code) || (error.status >= 400 && error.status < 500))
      const failure = { kind: 'start' as const, code: error instanceof ApiClientError ? error.code : 'IMPORT_FAILED' }
      if (knownRejected) dispatch({ type: 'taskFailed', operationId, failure, finishedAt: Date.now() })
      else dispatch({ type: 'disconnected', operationId, failure })
    }
  }, [dispatch, sendCancel, subscribe])

  const loadOptions = useCallback(async (id: string) => {
    try {
      const options = await getImportGenerationOptions()
      const current = composerRef.current
      if (!mounted.current || current?.id !== id) return
      setComposer({
        ...current,
        defaults: { status: 'ready', options },
        limitText: current.kind === 'import' && !current.limitEdited
          ? String(options.default_max_duration_minutes) : current.limitText,
      })
    } catch {
      const current = composerRef.current
      if (mounted.current && current?.id === id) setComposer({ ...current, defaults: { status: 'error' } })
    }
  }, [setComposer])

  const actions = useMemo<ImportSessionActions>(() => ({
    start: (file) => begin(() => importDocument(file), 'import'),
    openImport() {
      if (state.current.phase !== 'idle') { dispatch({ type: 'show' }); return }
      if (composerRef.current) return
      const id = crypto.randomUUID()
      setComposer({ kind: 'import', id, limitText: '', instructions: '', limitEdited: false, defaults: { status: 'loading' } })
      void loadOptions(id)
    },
    openShortening(snapshot) {
      if (state.current.phase !== 'idle') { dispatch({ type: 'show' }); return }
      if (composerRef.current) return
      const id = crypto.randomUUID()
      setComposer({ kind: 'shorten', id, snapshot: { ...snapshot }, limitText: '', instructions: '', defaults: { status: 'loading' } })
      void loadOptions(id)
    },
    updateComposer(id, patch) {
      const current = composerRef.current
      if (current?.id !== id) return
      if (current.kind === 'import' && patch.kind === 'import') {
        setComposer({ ...current, ...patch, limitEdited: current.limitEdited || patch.limitText !== undefined })
      } else if (current.kind === 'shorten' && patch.kind === 'shorten') {
        setComposer({ ...current, ...patch })
      }
    },
    closeComposer(id) {
      if (composerRef.current?.id === id) setComposer(undefined)
    },
    async retryComposerOptions(id) {
      const current = composerRef.current
      if (current?.id !== id || current.defaults.status !== 'error') return
      setComposer({ ...current, defaults: { status: 'loading' } })
      await loadOptions(id)
    },
    async submitComposer(id) {
      const current = composerRef.current
      if (state.current.phase !== 'idle' || current?.id !== id || current.defaults.status !== 'ready') return
      const options = current.defaults.options
      const minutes = parseDurationMinutes(current.limitText, options.min_duration_minutes, options.max_duration_minutes)
      if (current.kind === 'import') {
        const file = current.file
        if (!file || importFileProblem(file, options.max_upload_bytes)) return
        const isJson = isJsonImportFile(file)
        const instructions = isJson ? '' : current.instructions
        if (!isJson && (minutes === undefined
          || !generationInstructionsValid(instructions, options.max_instructions_characters))) return
        const maxDurationMinutes = isJson ? undefined : minutes
        const requestOptions = instructions.trim() ? { maxDurationMinutes, instructions } : { maxDurationMinutes }
        setComposer(undefined)
        await begin(() => importDocument(file, undefined, requestOptions), 'import', maxDurationMinutes)
        return
      }
      if (minutes === undefined) return
      const { snapshot, instructions } = current
      const title = normalizeShorteningTitle(snapshot.title)
      if (!title || shorteningSourceProblem(snapshot.sourceFountain, options)
        || !generationInstructionsValid(instructions, options.max_instructions_characters)) return
      setComposer(undefined)
      await begin(
        () => shortenDocument({ ...snapshot, title }, { targetDurationMinutes: minutes, instructions }),
        'shorten',
        minutes,
      )
    },
    show: () => dispatch({ type: 'show' }),
    hide: () => dispatch({ type: 'hide' }),
    askCancel: () => dispatch({ type: 'askCancel' }),
    dismissCancel: () => dispatch({ type: 'dismissCancel' }),
    async confirmCancel() {
      const current = state.current
      if (!current.operationId || !current.cancelConfirmationOpen || current.cancelIntent || isImportTerminal(current)) return
      dispatch({ type: 'cancelIntent', operationId: current.operationId })
      if (current.taskId) await sendCancel(current.operationId, current.taskId)
    },
    async reconnect() {
      const current = state.current
      if (current.phase !== 'unknown' || !current.taskId || !current.operationId) return
      dispatch({ type: 'reconnect', operationId: current.operationId })
      await subscribe(current.operationId, current.taskId)
    },
    consumeResult(expectedOperationId) {
      const current = state.current
      if (current.operationId !== expectedOperationId || current.phase !== 'completed' || !current.pendingResult || !current.taskId || current.discardPending) return
      const result = { operationId: expectedOperationId, taskId: current.taskId, draft: current.pendingResult }
      dispatch({ type: 'consume', operationId: expectedOperationId })
      generation.current++; controller.current?.abort()
      return result
    },
    async discardResult(expectedOperationId) {
      const current = state.current
      if (current.operationId !== expectedOperationId || current.phase !== 'completed' || !current.taskId || current.discardPending) return false
      dispatch({ type: 'discardStarted', operationId: expectedOperationId })
      let succeeded = false
      try { await discardImportDraft(current.taskId); succeeded = true } catch (error) { succeeded = error instanceof ApiClientError && error.status === 404 }
      dispatch({ type: 'discardFinished', operationId: expectedOperationId, succeeded })
      return succeeded
    },
    acknowledgeTerminal() { if (state.current.operationId) dispatch({ type: 'acknowledge', operationId: state.current.operationId }) },
  }), [begin, dispatch, loadOptions, sendCancel, setComposer, subscribe])
  useDesktopCloseGuard(
    session.pendingResult ? 'importResult' : session.phase !== 'idle' && !isImportTerminal(session) ? 'importRunning' : undefined,
    undefined,
    async () => {
      const current = state.current
      if (current.pendingResult && current.operationId) return actions.discardResult(current.operationId)
      if (current.operationId && !isImportTerminal(current) && !current.cancelIntent) {
        dispatch({ type: 'cancelIntent', operationId: current.operationId })
        if (current.taskId) await sendCancel(current.operationId, current.taskId)
      }
      return true
    },
  )
  return (
    <ImportContext.Provider value={{ session, actions }}>
      {children}
      {composer?.kind === 'import' && <ImportDialog key={composer.id} composer={composer} actions={actions} />}
      {composer?.kind === 'shorten' && <ShorteningDialog key={composer.id} composer={composer} actions={actions} />}
    </ImportContext.Provider>
  )
}
// oxlint-disable-next-line react/only-export-components -- Providerとhookの公開場所はSpecの内部契約。
export function useImportSession() {
  const value = useContext(ImportContext)
  if (!value) throw new Error('ImportSessionProvider is required.')
  return value
}
