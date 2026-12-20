import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { TFunction } from 'i18next'
import { FileInput, FileOutput, Save, Scissors, Search, Sparkles, Trash2 } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Group, Panel, Separator } from 'react-resizable-panels'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { toast } from 'sonner'

import type { DocumentDetail, Scene } from '@/api/contracts'
import { deleteDocument, discardImportDraft, getDocument, getValenceSimilarities, getVersion, getVersions, reanalyzeEmotionArc, reanalyzeImportDraftEmotionArc, saveImportDraft, updateDocument } from '@/api/documents'
import { cancelTask, streamTaskProgress } from '@/api/tasks'
import { ScriptContextMenu } from './ScriptContextMenu'
import { ScriptSearch } from './ScriptSearch'
import { useScriptHistory } from './use-script-history'
import { NarravantHeader } from '@/components/NarravantHeader'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useDesktopCloseGuard } from '@/desktop/close'
import { DesktopAbout } from '@/desktop/DesktopAbout'
import { useLocale } from '@/i18n/LocaleProvider'
import { isDocumentAccessRevoked, removeDocumentAccessCache } from '@/features/documents/document-access'
import { isGeminiAccessError, localizeUiError, toUiError } from '@/i18n/errors'
import { AnalysisContent, type AnalysisDraftUpdate } from './AnalysisContent'
import { AnalysisTabsPanel } from './AnalysisTabsPanel'
import { AudiobookPlayer } from './AudiobookPlayer'
import { DocumentList } from './DocumentList'
import { WorkbenchPanels } from './WorkbenchPanels'
import { canExportNative, exportFilename, serializeNativeJson } from './export'
import { countSceneHeadings, createUtteranceRangeLookup, playbackStartAtOffset, sceneHeadingRange, type PlaybackStartPosition } from './fountain-scenes'
import { useImportSession } from './ImportSessionProvider'
import { ImportAction } from './ImportAction'
import { ShortenAction } from './ShortenAction'
import { normalizeShorteningTitle } from './generation-input'
import { ImportTaskDialog } from './ImportTaskDialog'
import { createImportedDraftState, type AnalysisDraftState as DraftState } from './analysis-draft'
import { clearTextRangeMeasurement, scrollTextRangeIntoView } from './script-scroll'
import { TaskProgressDialog, type TaskProgressState } from './TaskProgressDialog'
import { ValenceSimilarityDialog } from './ValenceSimilarityDialog'
import { missingVoiceSpeakers } from './voice-assignments'
import { applyReanalysisArc } from './reanalyze-draft'
import { useVoiceLibrary } from './VoiceLibraryProvider'

interface RuntimeErrorState { title: string; message: string }

interface DocumentPlaybackStart extends PlaybackStartPosition { documentId: string }

const IMPORT_FILE_DESCRIPTION = 'Import a .fountain, .txt, .pdf, .fdx, or Native JSON (.json) script to start analysis.'
const PROGRESS_CLOCK_INTERVAL_MS = 1000

function isDraftForRoute(draft: DraftState | undefined, documentId: string | undefined): boolean {
  return Boolean(draft && (draft.base.document_id === documentId || (!documentId && draft.importTaskId)))
}

function hasUnsavedChanges({ value, base, pendingCurrentVersionId }: DraftState): boolean {
  if (!value.is_saved || pendingCurrentVersionId !== undefined) return true
  const editable = ({
    title, source_fountain, metadata, analysis, emotion_arc, narrator, voice_assignments, pronunciation_dictionary,
  }: DocumentDetail) => ({
    title, source_fountain, metadata, analysis, emotion_arc, narrator, voice_assignments, pronunciation_dictionary,
  })
  return JSON.stringify(editable(value)) !== JSON.stringify(editable(base))
}

function apiErrorMessage(t: TFunction<'errors'>, error: unknown, fallback: string): string {
  const detail = toUiError(error, 'HTTP_ERROR')
  if (isGeminiAccessError(detail.code)) return localizeUiError(t, detail).message
  if (error instanceof Error && 'status' in error) {
    const status = (error as Error & { status: number }).status
    if (status === 404) return localizeUiError(t, { code: 'DOCUMENT_NOT_FOUND' }).message
    if (status === 409) return localizeUiError(t, { code: 'CONFLICT' }).message
    if (status === 422) return error.message
  }
  return error instanceof Error ? error.message : fallback
}

function IconAction({ children, label, onClick, destructive = false, disabled = false }: { children: React.ReactNode; label: string; onClick?: () => void; destructive?: boolean; disabled?: boolean }) {
  return <Tooltip><TooltipTrigger asChild><Button aria-label={label} disabled={disabled} onClick={onClick} size="icon" variant="ghost"><span className={destructive ? 'text-destructive' : undefined}>{children}</span></Button></TooltipTrigger><TooltipContent>{label}</TooltipContent></Tooltip>
}

// Keep the list and panels mounted during loading to preserve scroll across document changes.
function AnalysisLayout({ documentId, onBeforeNavigate, onRequestNavigate, actions = <ImportAction />, tabs, editor, content, children }: {
  documentId?: string
  onBeforeNavigate: () => void
  onRequestNavigate?: (documentId: string) => void
  actions?: React.ReactNode
  tabs?: React.ReactNode
  editor?: React.ReactNode
  content?: React.ReactNode
  children?: React.ReactNode
}) {
  return <main className={`flex h-svh flex-col overflow-hidden bg-background ${window.narravantDesktop ? 'min-w-0' : 'min-w-[1180px]'}`}>
    <NarravantHeader actions={actions} />
    <WorkbenchPanels
      left={<Group className="h-full" orientation="vertical">
        <Panel defaultSize="40" minSize="20"><aside className="h-full overflow-hidden border-b bg-card"><DocumentList activeDocumentId={documentId} onBeforeNavigate={onBeforeNavigate} onRequestNavigate={onRequestNavigate} /></aside></Panel>
        <Separator className="h-px bg-border hover:bg-primary/50" />
        <Panel defaultSize="60" minSize="20">{tabs}</Panel>
      </Group>}
      script={editor}
      characters={<aside className="h-full overflow-hidden bg-card">{content}</aside>}
    />
    {children}
  </main>
}

export function AnalysisPage() {
  const { t } = useTranslation(['analysis', 'common', 'importExport', 'errors'])
  const { t: errorT } = useTranslation('errors')
  const { openManagement } = useVoiceLibrary()
  const { setLocale } = useLocale()
  const defaultImportTitle = t('analysis:import.defaultTitle')
  const { documentId } = useParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [activeSceneNumber, setActiveSceneNumber] = useState<number>()
  const [sceneJumpVersion, setSceneJumpVersion] = useState(0)
  const [similarityOpen, setSimilarityOpen] = useState(false)
  const [reanalyzeOpen, setReanalyzeOpen] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [aboutOpen, setAboutOpen] = useState(false)
  const [deletedDocumentId, setDeletedDocumentId] = useState<string>()
  const activeDocumentId = documentId && documentId !== deletedDocumentId ? documentId : undefined
  const [selectedVersionId, setSelectedVersionId] = useState<number>()
  const [draftState, setDraftState] = useState<DraftState>()
  const [historyTarget, setHistoryTarget] = useState<number | null>()
  const [historyConfirmOpen, setHistoryConfirmOpen] = useState(false)
  const [taskProgress, setTaskProgress] = useState<TaskProgressState>()
  const hasActiveTask = taskProgress !== undefined && taskProgress.terminal === undefined
  const [exportOpen, setExportOpen] = useState(false)
  const [runtimeError, setRuntimeError] = useState<RuntimeErrorState>()
  const [progressClock, setProgressClock] = useState(() => Date.now())
  const [isPlaybackActive, setIsPlaybackActive] = useState(false)
  const [playbackStopVersion, setPlaybackStopVersion] = useState(0)
  const [playbackStart, setPlaybackStart] = useState<DocumentPlaybackStart>()
  const [missingVoices, setMissingVoices] = useState<string[]>()
  const [importTitleOpen, setImportTitleOpen] = useState(false)
  const [importTitle, setImportTitle] = useState('')
  const taskAbortRef = useRef<AbortController | undefined>(undefined)
  const reanalysisSnapshotRef = useRef<{ documentId: string; currentVersionId: number; sourceFountain: string; importTaskId?: string } | undefined>(undefined)
  const stopPlayback = useCallback(() => {
    setPlaybackStopVersion((version) => version + 1)
    setIsPlaybackActive(false)
  }, [])
  const documentQuery = useQuery({ queryKey: ['document', activeDocumentId], queryFn: () => getDocument(activeDocumentId!), enabled: Boolean(activeDocumentId) })
  const versionsQuery = useQuery({ queryKey: ['document', activeDocumentId, 'versions'], queryFn: () => getVersions(activeDocumentId!), enabled: Boolean(activeDocumentId) })
  const similaritiesQuery = useQuery({ queryKey: ['document', activeDocumentId, 'valence-similarities'], queryFn: () => getValenceSimilarities(activeDocumentId!), enabled: Boolean(activeDocumentId && similarityOpen) })
  const versionQuery = useQuery({ queryKey: ['document', activeDocumentId, 'version', selectedVersionId], queryFn: () => getVersion(activeDocumentId!, selectedVersionId!), enabled: Boolean(activeDocumentId && selectedVersionId) })

  useEffect(() => {
    queryClient.removeQueries({ queryKey: ['document', undefined] })
  }, [queryClient, activeDocumentId])

  const revokedHandledRef = useRef<string | undefined>(undefined)

  useEffect(() => {
    revokedHandledRef.current = undefined
  }, [documentId])

  const handleAccessRevoked = useCallback(async (docId: string) => {
    if (revokedHandledRef.current === docId) return
    revokedHandledRef.current = docId

    taskAbortRef.current?.abort()
    setDeletedDocumentId(docId)

    await removeDocumentAccessCache(queryClient, docId)
    await queryClient.invalidateQueries({ queryKey: ['documents'] })
    toast.error('This document is no longer available.')
    navigate('/analysis/new', { replace: true })
  }, [queryClient, navigate])

  useEffect(() => {
    if (!documentId) return
    if (isDocumentAccessRevoked(documentQuery.error)) {
      void handleAccessRevoked(documentId)
    } else if (isDocumentAccessRevoked(versionQuery.error)) {
      void handleAccessRevoked(documentId)
    }
  }, [documentId, documentQuery.error, versionQuery.error, handleAccessRevoked])
  const saveMutation = useMutation({
    mutationFn: async (titleForImportedDraft?: string) => {
      const draft = isDraftForRoute(draftState, documentId) ? draftState : undefined
      if (!draft) throw new Error('No draft available to save.')
      if (draft.importTaskId) {
        const published = await saveImportDraft(draft.importTaskId, {
          title: titleForImportedDraft?.trim() || draft.value.title,
          fountain_text: draft.value.source_fountain,
          metadata: draft.value.metadata,
          analysis: draft.value.analysis,
          emotion_arc: draft.value.emotion_arc,
          narrator: draft.value.narrator,
          voice_assignments: draft.value.voice_assignments,
          pronunciation_dictionary: draft.value.pronunciation_dictionary,
        })
        return getDocument(published.document_id)
      }
      return updateDocument(documentId!, {
        expected_version: draft.base.expected_version,
        base_version_id: draft.base.version_id,
        title: draft.value.title,
        fountain_text: draft.value.source_fountain,
        metadata: draft.value.metadata,
        analysis: draft.value.analysis,
        emotion_arc: draft.value.emotion_arc,
        narrator: draft.value.narrator,
        voice_assignments: draft.value.voice_assignments,
        ...(JSON.stringify(draft.value.pronunciation_dictionary) !== JSON.stringify(draft.base.pronunciation_dictionary) ? { pronunciation_dictionary: draft.value.pronunciation_dictionary } : {}),
      })
    },
    onSuccess: async (saved) => {
      const key = ['document', saved.document_id]
      await queryClient.cancelQueries({ queryKey: key, exact: true })
      const latest = queryClient.setQueryData<DocumentDetail>(key, current =>
        current && current.expected_version > saved.expected_version ? current : saved) ?? saved
      setSelectedVersionId(undefined)
      setDraftState({ base: structuredClone(latest), value: structuredClone(latest) })
      await queryClient.invalidateQueries({ queryKey: ['document', documentId, 'versions'] })
      await queryClient.invalidateQueries({ queryKey: ['documents'] })
      if (!documentId) navigate(`/analysis/${saved.document_id}`, { replace: true })
      toast.success('Changes saved.')
    },
    onError: (error) => {
      const saveFailed = localizeUiError(errorT, { code: 'SAVE_FAILED' }).message
      const message = window.narravantDesktop && error instanceof Error && 'status' in error && error.status === 409
        ? t('analysis:runtime.saveConflict') : apiErrorMessage(errorT, error, saveFailed)
      setRuntimeError({ title: saveFailed, message })
    },
  })

  const { mutate: saveDraft } = saveMutation
  const requestSave = useCallback(() => {
    if (hasActiveTask) return
    stopPlayback()
    const draft = isDraftForRoute(draftState, documentId) ? draftState : undefined
    if (draft?.importTaskId) {
      setImportTitle(draft.value.title.trim() || defaultImportTitle)
      setImportTitleOpen(true)
      return
    }
    saveDraft()
  }, [hasActiveTask, stopPlayback, draftState, documentId, defaultImportTitle, saveDraft])

  const confirmImportSave = () => {
    const title = importTitle.trim()
    if (!title) return
    stopPlayback()
    setImportTitleOpen(false)
    saveMutation.mutate(title)
  }
  const deleteMutation = useMutation({
    mutationFn: async () => {
      const targetDocumentId = documentId!
      stopPlayback()
      await deleteDocument(targetDocumentId)
      return targetDocumentId
    },
    onSuccess: async (deletedId) => {
      revokedHandledRef.current = deletedId
      taskAbortRef.current?.abort()
      setDeletedDocumentId(deletedId)
      setDeleteOpen(false)
      setDraftState(undefined)
      setSelectedVersionId(undefined)
      setActiveSceneNumber(undefined)
      navigate('/analysis/new', { replace: true })
      await removeDocumentAccessCache(queryClient, deletedId)
      await queryClient.invalidateQueries({ queryKey: ['documents'] })
      toast.success('Document deleted.')
    },
    onError: (error) => toast.error(apiErrorMessage(errorT, error, localizeUiError(errorT, { code: 'DELETE_FAILED' }).message)),
  })
  const reanalyzeMutation = useMutation({
    mutationFn: async () => {
      const snapshot = reanalysisSnapshotRef.current
      if (!snapshot) throw new Error('Reanalysis requires the active document draft.')
      if (!snapshot.importTaskId && snapshot.documentId !== documentId) {
        throw new Error('Reanalysis requires the active saved document snapshot.')
      }
      const accepted = snapshot.importTaskId
        ? await reanalyzeImportDraftEmotionArc(snapshot.importTaskId, snapshot.sourceFountain)
        : await reanalyzeEmotionArc(snapshot.documentId, snapshot.sourceFountain)
      const controller = new AbortController()
      taskAbortRef.current = controller
      setTaskProgress({
        taskId: accepted.task_id,
        operation: 'reanalyze',
        phase: 'queued',
        percentage: 0,
        startedAt: Date.now(),
      })
      void streamTaskProgress(accepted.task_id, {
        onProgress: ({ phase, percentage, received_characters }) => {
          setTaskProgress((current) =>
            current?.taskId === accepted.task_id
              ? {
                ...current,
                phase,
                percentage,
                receivedCharacters: received_characters,
                cancelRequestPending: phase === 'cancelling' ? false : current.cancelRequestPending,
              }
              : current,
          )
        },
        onCompleted: (completed) => {
          if (!completed.reanalysis) {
            setTaskProgress((current) =>
              current?.taskId === accepted.task_id
                ? { ...current, cancelRequestPending: false, terminal: 'error' }
                : current,
            )
            setRuntimeError({
              title: t('analysis:runtime.reanalyzeIncompleteTitle'),
              message: t('analysis:runtime.reanalyzeIncompleteMessage'),
            })
            return
          }
          setTaskProgress((current) =>
            current?.taskId === accepted.task_id
              ? {
                ...current,
                phase: 'completed',
                percentage: 100,
                cancelRequestPending: false,
                terminal: 'completed',
              }
              : current,
          )
          const emotionArc = completed.reanalysis.emotion_arc
          if (completed.document_id !== snapshot.documentId || completed.version_id !== snapshot.currentVersionId) return
          setDraftState((current) => {
            if (
              !current
              || current.base.document_id !== snapshot.documentId
              || current.base.current_version_id !== snapshot.currentVersionId
              || current.value.source_fountain !== snapshot.sourceFountain
            ) return current
            return { ...current, value: { ...current.value, ...applyReanalysisArc(current.value, emotionArc) } }
          })
        },
        onError: (error) => {
          setTaskProgress((current) =>
            current?.taskId === accepted.task_id
              ? { ...current, cancelRequestPending: false, terminal: 'error' }
              : current,
          )
          const message = isGeminiAccessError(error.code) ? localizeUiError(errorT, { code: error.code }).message : error.message
          setRuntimeError({ title: localizeUiError(errorT, { code: 'REANALYSIS_FAILED' }).message, message })
        },
        onCancelled: () => {
          setTaskProgress((current) =>
            current?.taskId === accepted.task_id
              ? { ...current, phase: 'cancelled', cancelRequestPending: false, terminal: 'cancelled' }
              : current,
          )
        },
      }, undefined, controller.signal).catch((error: unknown) => {
        if (!controller.signal.aborted) {
          const message = error instanceof Error ? error.message : localizeUiError(errorT, { code: 'SSE_DISCONNECTED' }).message
          setTaskProgress((current) =>
            current?.taskId === accepted.task_id
              ? { ...current, cancelRequestPending: false, terminal: 'error' }
              : current,
          )
          setRuntimeError({ title: t('analysis:runtime.reanalyzeConnectionTitle'), message })
        }
      })
    },
    onSuccess: () => { setReanalyzeOpen(false); toast.success(t('analysis:runtime.reanalyzeStarted')) },
    onError: (error) => toast.error(apiErrorMessage(errorT, error, localizeUiError(errorT, { code: 'REANALYSIS_FAILED' }).message)),
  })
  const loadedDocument = selectedVersionId ? versionQuery.data : documentQuery.data
  useEffect(() => {
    if (!loadedDocument) return
    queueMicrotask(() => setDraftState((current) => {
      if (current?.base.document_id === loadedDocument.document_id) {
        const sameVersion = current.base.version_id === loadedDocument.version_id
        const sameCurrentVersion = current.base.current_version_id === loadedDocument.current_version_id
        if ((!sameVersion || !sameCurrentVersion) &&
            current.pendingCurrentVersionId === selectedVersionId && hasUnsavedChanges(current)) return current
        if (sameVersion) {
          if (current.importTaskId || loadedDocument.expected_version <= current.base.expected_version) return current
          // Renaming advances the revision counter without creating a content version.
          const { title, expected_version, current_version_id } = loadedDocument
          return {
            ...current,
            base: { ...current.base, title, expected_version, current_version_id },
            value: {
              ...current.value, expected_version, current_version_id,
              title: current.value.title === current.base.title ? title : current.value.title,
            },
          }
        }
      }
      return { base: structuredClone(loadedDocument), value: structuredClone(loadedDocument), pendingCurrentVersionId: selectedVersionId }
    }))
  }, [loadedDocument, selectedVersionId])
  const activeDraftState = isDraftForRoute(draftState, activeDocumentId) ? draftState : undefined
  const document = activeDraftState?.value ?? loadedDocument
  const isDirty = useMemo(() => Boolean(activeDraftState && hasUnsavedChanges(activeDraftState)), [activeDraftState])
  useDesktopCloseGuard(
    isDirty ? 'draft' : undefined,
    document?.capabilities.can_edit && !saveMutation.isPending && !hasActiveTask ? async () => {
      try {
        const title = activeDraftState?.importTaskId
          ? (importTitleOpen ? importTitle.trim() : activeDraftState.value.title.trim()) || defaultImportTitle
          : undefined
        await saveMutation.mutateAsync(title)
        return true
      } catch {
        return false
      }
    } : undefined,
  )
  useDesktopCloseGuard(isPlaybackActive ? 'playback' : undefined, undefined, () => { stopPlayback(); return true })
  useDesktopCloseGuard(hasActiveTask || saveMutation.isPending ? 'busy' : undefined)
  const updateDraft = (update: AnalysisDraftUpdate & Partial<Pick<DocumentDetail, 'emotion_arc' | 'source_fountain'>>) => {
    if (isPlaybackActive) stopPlayback()
    setDraftState((current) => current && isDraftForRoute(current, documentId) ? { ...current, value: { ...current.value, ...update, metadata: update.metadata ?? current.value.metadata, analysis: update.analysis ?? current.value.analysis, emotion_arc: update.emotion_arc ?? current.value.emotion_arc, source_fountain: update.source_fountain ?? current.value.source_fountain } } : current)
  }
  const confirmReanalysis = () => {
    if (!document) return
    reanalysisSnapshotRef.current = {
      documentId: document.document_id,
      currentVersionId: document.current_version_id,
      sourceFountain: document.source_fountain,
      importTaskId: activeDraftState?.importTaskId,
    }
    reanalyzeMutation.mutate()
  }
  const selectHistoryVersion = (versionId: number) => {
    stopPlayback()
    const target = versionId === documentQuery.data?.version_id ? null : versionId
    if (isDirty) {
      setHistoryTarget(target)
      setHistoryConfirmOpen(true)
      return
    }
    setSelectedVersionId(target ?? undefined)
  }
  const discardAndSwitchHistory = async () => {
    try {
      if (activeDraftState?.importTaskId) {
        await discardImportDraft(activeDraftState.importTaskId)
        setDraftState(documentQuery.data ? { base: documentQuery.data, value: documentQuery.data } : undefined)
        setHistoryConfirmOpen(false)
        return
      }
      setDraftState(undefined)
      setSelectedVersionId(historyTarget ?? undefined)
      setHistoryConfirmOpen(false)
    } catch (error) {
      const discardFailed = localizeUiError(errorT, { code: 'DISCARD_FAILED' }).message; setRuntimeError({ title: discardFailed, message: apiErrorMessage(errorT, error, discardFailed) })
    }
  }
  const selectedScene = useMemo(() => document?.scenes.find((scene) => scene.scene_number === activeSceneNumber), [activeSceneNumber, document?.scenes])

  useEffect(() => () => { taskAbortRef.current?.abort() }, [])
  useEffect(() => {
    if (!hasActiveTask) return
    const timer = window.setInterval(() => setProgressClock(Date.now()), PROGRESS_CLOCK_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [hasActiveTask])
  const { session: importSession, actions: importActions } = useImportSession()
  const [interaction, setInteraction] = useState<{ documentId: string; busy: boolean; editorOpen: boolean }>()
  const [switchRequest, setSwitchRequest] = useState<{ operationId?: string; targetId?: string; currentDocumentId?: string; currentImportTaskId?: string; draft?: DraftState }>()
  const switching = useRef(false)
  const [switchPending, setSwitchPending] = useState(false)
  const interactionBlocked = interaction?.documentId === document?.document_id && (interaction?.busy || interaction?.editorOpen)
  const applicationBlocked = Boolean(saveMutation.isPending || reanalyzeMutation.isPending || hasActiveTask || interactionBlocked || importTitleOpen || reanalyzeOpen || deleteMutation.isPending)
  const switchBlocked = applicationBlocked || switchPending
  const canSaveDraft = Boolean(document?.capabilities.can_edit && isDirty && !isPlaybackActive && !hasActiveTask)
  const canSaveFromMenu = canSaveDraft && !switchBlocked
  const canShorten = Boolean(document?.source_fountain.trim()) && importSession.phase === 'idle' && !switchBlocked
  const canExport = Boolean(document) && !switchBlocked
  const canDelete = Boolean(document?.capabilities.can_delete) && !switchBlocked
  const draftTaskId = activeDraftState?.importTaskId
  const openShortening = useCallback(() => {
    if (!canShorten || !document) return
    const normalized = normalizeShorteningTitle(document.title)
    importActions.openShortening({
      sourceKey: draftTaskId ?? String(document.document_id) + ':' + document.version_id,
      title: normalized === '' ? defaultImportTitle : normalized ?? document.title,
      sourceFountain: document.source_fountain,
      sourceLanguage: document.source_language,
    })
  }, [canShorten, document, draftTaskId, defaultImportTitle, importActions])
  const openExport = useCallback(() => { stopPlayback(); setExportOpen(true) }, [stopPlayback])
  const openDelete = useCallback(() => { stopPlayback(); setDeleteOpen(true) }, [stopPlayback])
  useEffect(() => {
    void window.narravantDesktop?.setDocumentMenu?.({ save: canSaveFromMenu, shorten: canShorten,
      exportable: canExport, removable: canDelete })
  }, [canSaveFromMenu, canShorten, canExport, canDelete])
  useEffect(() => window.narravantDesktop?.onMenuAction?.(action => {
    switch (action) {
      case 'en':
      case 'ja':
        setLocale(action)
        return
      case 'voices':
        openManagement()
        return
      case 'about':
        setAboutOpen(true)
        return
      case 'import':
        if (importSession.phase === 'idle') importActions.openImport()
        else importActions.show()
        return
      case 'save':
        if (canSaveFromMenu) requestSave()
        return
      case 'shorten':
        openShortening()
        return
      case 'export':
        if (canExport) openExport()
        return
      case 'delete':
        if (canDelete) openDelete()
    }
  }), [setLocale, openManagement, importSession.phase, importActions, canSaveFromMenu, requestSave,
    openShortening, canExport, openExport, canDelete, openDelete])
  const currentSnapshot = useRef({ documentId, draft: activeDraftState, switchBlocked: applicationBlocked, operationId: importSession.operationId })
  useEffect(() => {
    currentSnapshot.current = { documentId, draft: activeDraftState, switchBlocked: applicationBlocked, operationId: importSession.operationId }
  })
  const applySwitch = async (request: NonNullable<typeof switchRequest>) => {
    const latest = () => {
      const current = currentSnapshot.current
      return current.documentId === request.currentDocumentId && current.draft === request.draft
        && !current.switchBlocked && (!request.operationId || current.operationId === request.operationId)
    }
    if (switching.current || !latest()) { setSwitchRequest(undefined); return }
    switching.current = true
    // 応答待ちは操作を止めるが、確認前・取消時には再生と結果を変更しない。
    try {
      if (request.currentImportTaskId) {
        setSwitchPending(true)
        try { await discardImportDraft(request.currentImportTaskId) } catch (error) {
          if (!(error instanceof Error && 'status' in error && error.status === 404)) throw error
        }
        // 自分自身のpending以外の変更を再確認する。
        if (!latest()) { setSwitchRequest(undefined); return }
      }
      if (request.operationId) {
        const pending = importActions.consumeResult(request.operationId)
        if (!pending) return
        const next = createImportedDraftState(pending.draft, pending.taskId, defaultImportTitle, new Date().toISOString())
        stopPlayback(); setActiveSceneNumber(undefined); setSelectedVersionId(undefined)
        setDraftState(next)
        if (documentId) navigate('/analysis/new', { replace: true })
      } else if (request.targetId) {
        stopPlayback(); setDraftState(undefined); setSelectedVersionId(undefined); setActiveSceneNumber(undefined)
        navigate(`/analysis/${request.targetId}`)
      }
      setSwitchRequest(undefined)
    } catch {
      setSwitchRequest(undefined)
      const message = localizeUiError(errorT, { code: 'DISCARD_FAILED' }).message
      setRuntimeError({ title: message, message })
    } finally { switching.current = false; setSwitchPending(false) }
  }
  const requestSwitch = (target: { operationId?: string; targetId?: string }) => {
    if (switchBlocked || switching.current) return
    if (target.operationId && (importSession.phase !== 'completed' || importSession.operationId !== target.operationId || importSession.discardPending)) return
    if (target.targetId && target.targetId === documentId) return
    const request = { ...target, currentDocumentId: documentId, currentImportTaskId: activeDraftState?.importTaskId, draft: activeDraftState }
    if (isDirty || isPlaybackActive || activeDraftState?.importTaskId) setSwitchRequest(request)
    else void applySwitch(request)
  }
  const importDialog = <><ImportTaskDialog blockedReason={switchBlocked ? t('analysis:backgroundImport.wait') : undefined} onOpenResult={(operationId) => requestSwitch({ operationId })} />
    <AlertDialog open={Boolean(switchRequest)} onOpenChange={(open) => { if (!open && !switching.current) setSwitchRequest(undefined) }}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:backgroundImport.switchTitle')}</AlertDialogTitle><AlertDialogDescription>{t(switchRequest?.currentImportTaskId && switchRequest.operationId && importSession.operation === 'shorten'
      ? 'analysis:generation.discardCurrentDraft' : 'analysis:backgroundImport.switchDescription')}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel disabled={switchPending} onClick={() => { if (switchRequest?.operationId) importActions.hide() }}>{t('analysis:backgroundImport.back')}</AlertDialogCancel><AlertDialogAction disabled={Boolean(switchBlocked)} onClick={() => { if (switchRequest) void applySwitch(switchRequest) }}>{t(switchRequest?.operationId ? 'analysis:backgroundImport.switchConfirm' : 'analysis:backgroundImport.navigateConfirm')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog></>

  const cancelActiveTask = useCallback(async () => {
    const taskId = taskProgress?.taskId
    if (
      !taskId
      || taskProgress.terminal
      || taskProgress.phase === 'cancelling'
      || taskProgress.cancelRequestPending
    ) return

    const previousPhase = taskProgress.phase
    setTaskProgress((current) => current?.taskId === taskId
      ? { ...current, phase: 'cancelling', cancelRequestPending: true }
      : current)

    try {
      await cancelTask(taskId)
    } catch (error) {
      setTaskProgress((current) => (
        current?.taskId === taskId && current.cancelRequestPending
          ? { ...current, phase: previousPhase, cancelRequestPending: false }
          : current
      ))
      toast.error(error instanceof Error ? error.message : localizeUiError(errorT, { code: 'HTTP_ERROR' }).message)
    }
  }, [errorT, taskProgress])

  const dismissTaskProgress = useCallback(() => {
    if (taskProgress?.terminal) setTaskProgress(undefined)
  }, [taskProgress?.terminal])

  const withImportDialog = (workspace: React.ReactNode) => <>{workspace}{importDialog}{aboutOpen && <DesktopAbout onClose={() => setAboutOpen(false)} />}</>
  const desktopActions = window.narravantDesktop && <>
    <ImportAction />
    <IconAction disabled={!canShorten} label={t('analysis:generation.shorten')} onClick={openShortening}><Scissors /></IconAction>
    <IconAction disabled={!canExport} label={t('importExport:export.title')} onClick={openExport}><FileOutput /></IconAction>
    <IconAction disabled={!canDelete} destructive label={t('common:actions.delete')} onClick={openDelete}><Trash2 /></IconAction>
  </>
  if (!activeDocumentId && !document) return withImportDialog(<AnalysisLayout {...emptyAnalysisLayoutProps(t('importExport:import.begin'))} actions={desktopActions}><TaskProgressDialog now={progressClock} onCancel={cancelActiveTask} onDismiss={dismissTaskProgress} task={taskProgress} /><RuntimeErrorDialog error={runtimeError} onDismiss={() => setRuntimeError(undefined)} /></AnalysisLayout>)
  if (!document && (documentQuery.isPending || (selectedVersionId !== undefined && versionQuery.isPending))) return withImportDialog(<AnalysisLayout actions={desktopActions} documentId={documentId} onBeforeNavigate={stopPlayback} onRequestNavigate={(targetId) => requestSwitch({ targetId })} editor={<div className="grid h-full place-items-center text-sm text-muted-foreground">Loading document…</div>}><TaskProgressDialog now={progressClock} onCancel={cancelActiveTask} onDismiss={dismissTaskProgress} task={taskProgress} /><RuntimeErrorDialog error={runtimeError} onDismiss={() => setRuntimeError(undefined)} /></AnalysisLayout>)
  if ((!activeDraftState && (documentQuery.isError || (selectedVersionId !== undefined && versionQuery.isError))) || !document) return withImportDialog(<AnalysisLayout actions={desktopActions} documentId={documentId} onBeforeNavigate={stopPlayback} onRequestNavigate={(targetId) => requestSwitch({ targetId })} editor={<div className="text-center"><p className="text-sm text-muted-foreground">Unable to load document.</p><Button asChild className="mt-4" variant="outline"><Link to="/analysis/new">{t('common:actions.retry')}</Link></Button></div>}><TaskProgressDialog now={progressClock} onCancel={cancelActiveTask} onDismiss={dismissTaskProgress} task={taskProgress} /><RuntimeErrorDialog error={runtimeError} onDismiss={() => setRuntimeError(undefined)} /></AnalysisLayout>)

  const canReanalyze = !selectedVersionId
    && document.analysis.status === 'completed'
    && document.capabilities.can_edit
    && !isPlaybackActive
    && Boolean(document.source_fountain.trim())
    && !saveMutation.isPending
    && !reanalyzeMutation.isPending
    && !taskProgress

  return withImportDialog(<AnalysisLayout documentId={documentId} onBeforeNavigate={stopPlayback} onRequestNavigate={(targetId) => requestSwitch({ targetId })}
    actions={desktopActions ?? <><ImportAction /><ShortenAction
      sourceKey={activeDraftState?.importTaskId ?? String(document.document_id) + ':' + document.version_id}
      title={document.title}
      sourceFountain={document.source_fountain}
    /><IconAction label={t('importExport:export.title')} onClick={openExport}><FileOutput /></IconAction><IconAction disabled={!document.capabilities.can_delete} destructive label={t('common:actions.delete')} onClick={openDelete}><Trash2 /></IconAction></>}
    tabs={<AnalysisTabsPanel importTaskId={activeDraftState?.importTaskId} activeSceneNumber={activeSceneNumber} document={document} onDraftChange={!isPlaybackActive ? updateDraft : undefined} onOpenSimilarities={() => setSimilarityOpen(true)} onReanalyze={canReanalyze ? () => setReanalyzeOpen(true) : undefined} onSceneSelect={(sceneNumber) => { stopPlayback(); setActiveSceneNumber(sceneNumber); setSceneJumpVersion((version) => version + 1); setPlaybackStart({ documentId: document.document_id, sceneNumber, utteranceIndex: 0 }) }} onSelectVersion={selectHistoryVersion} titleMode={document.capabilities.can_edit && !isPlaybackActive ? 'editable' : 'readonly'} versions={versionsQuery.data?.items ?? []} />}
    editor={<EditorPane key={activeDraftState?.importTaskId ?? document.document_id + ':' + (selectedVersionId ?? 'current')} activeScene={selectedScene} editable={Boolean(document.capabilities.can_edit && !isPlaybackActive)} isSaving={saveMutation.isPending} onChange={(source_fountain) => updateDraft({ source_fountain })} onCursorPositionChange={(position) => setPlaybackStart(position ? { ...position, documentId: document.document_id } : undefined)} onSave={requestSave} isPlaybackActive={isPlaybackActive} player={(onPositionChange) => <AudiobookPlayer documentId={document.document_id} draft={activeDraftState?.importTaskId || isDirty || playbackStart?.sourceOffset !== undefined ? { source_fountain: document.source_fountain, source_language: document.source_language, voice_assignments: document.voice_assignments ?? [], pronunciation_dictionary: document.pronunciation_dictionary } : undefined} isPlaying={isPlaybackActive} onBeforePlay={() => { const missing = missingVoiceSpeakers(document); if (missing.length > 0) { setMissingVoices(missing); return false } return true }} onPlaybackPositionChange={onPositionChange} onPlayingChange={setIsPlaybackActive} onSceneJump={(sceneNumber) => { stopPlayback(); setActiveSceneNumber(sceneNumber); setSceneJumpVersion((version) => version + 1); setPlaybackStart({ documentId: document.document_id, sceneNumber, utteranceIndex: 0 }) }} playbackStart={playbackStart?.documentId === document.document_id ? playbackStart : undefined} scenes={document.scenes} stopSignal={playbackStopVersion} />} saveEnabled={canSaveDraft} sceneJumpVersion={sceneJumpVersion} value={document.source_fountain} />}
    content={<AnalysisContent onInteractionStateChange={setInteraction} document={document} isDraft={Boolean(activeDraftState?.importTaskId)} onDraftChange={!isPlaybackActive ? updateDraft : undefined} titleMode={document.capabilities.can_edit && !isPlaybackActive ? 'editable' : 'readonly'} />}
  >
    <ValenceSimilarityDialog items={similaritiesQuery.data?.items.map((item) => ({ label: item.name, value: item.percentage.toFixed(2) })) ?? []} onOpenChange={setSimilarityOpen} open={similarityOpen} />
    <ReanalyzeDialog isPending={reanalyzeMutation.isPending} onConfirm={confirmReanalysis} onOpenChange={setReanalyzeOpen} open={reanalyzeOpen} />
    <ImportTitleDialog isPending={saveMutation.isPending} onConfirm={confirmImportSave} onOpenChange={setImportTitleOpen} onTitleChange={setImportTitle} open={importTitleOpen} title={importTitle} />
    <AlertDialog onOpenChange={setHistoryConfirmOpen} open={historyConfirmOpen}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>Discard unsaved changes?</AlertDialogTitle><AlertDialogDescription>Choose a history version only after discarding the current unsaved draft.</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>Cancel</AlertDialogCancel><AlertDialogAction onClick={() => { void discardAndSwitchHistory() }}>Discard and switch</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
    <AlertDialog onOpenChange={setDeleteOpen} open={deleteOpen}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:dialogs.deleteTitle')}</AlertDialogTitle><AlertDialogDescription>{t('analysis:dialogs.deleteDescription', { title: document.title })}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>{t('common:actions.cancel')}</AlertDialogCancel><AlertDialogAction className="bg-destructive text-destructive-foreground hover:bg-destructive/90" disabled={deleteMutation.isPending} onClick={() => deleteMutation.mutate()}>{t('common:actions.delete')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
    <ExportDialog document={document} onOpenChange={setExportOpen} open={exportOpen} />
    <TaskProgressDialog now={progressClock} onCancel={cancelActiveTask} onDismiss={dismissTaskProgress} task={taskProgress} />
    <RuntimeErrorDialog error={runtimeError} onDismiss={() => setRuntimeError(undefined)} />
    <MissingVoicesDialog onDismiss={() => setMissingVoices(undefined)} speakers={missingVoices} />
  </AnalysisLayout>)
}

function MissingVoicesDialog({ onDismiss, speakers }: { onDismiss: () => void; speakers: string[] | undefined }) {
  const { t } = useTranslation(['analysis', 'common'])
  return <AlertDialog onOpenChange={(open) => { if (!open) onDismiss() }} open={Boolean(speakers && speakers.length > 0)}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:voices.missingVoicesTitle')}</AlertDialogTitle><AlertDialogDescription>{t('analysis:voices.missingVoicesBody')}</AlertDialogDescription></AlertDialogHeader><ul className="list-disc pl-5 text-sm text-muted-foreground">{(speakers ?? []).map((speaker) => <li key={speaker}>{speaker}</li>)}</ul><AlertDialogFooter><AlertDialogAction onClick={onDismiss}>{t('common:actions.close')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
}

function RuntimeErrorDialog({ error, onDismiss }: { error: RuntimeErrorState | undefined; onDismiss: () => void }) {
  return <AlertDialog onOpenChange={(open) => { if (!open) onDismiss() }} open={Boolean(error)}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{error?.title}</AlertDialogTitle><AlertDialogDescription>{error?.message}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogAction onClick={onDismiss}>Close</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
}

function ImportTitleDialog({ isPending, onConfirm, onOpenChange, onTitleChange, open, title }: { isPending: boolean; onConfirm: () => void; onOpenChange: (open: boolean) => void; onTitleChange: (title: string) => void; open: boolean; title: string }) {
  const { t } = useTranslation(['analysis', 'common'])
  return <Dialog onOpenChange={onOpenChange} open={open}><DialogContent><DialogHeader><DialogTitle>{t('analysis:dialogs.importSaveTitle')}</DialogTitle><DialogDescription>{t('analysis:dialogs.importSaveDescription')}</DialogDescription></DialogHeader><Input aria-label={t('analysis:dialogs.importSaveTitle')} autoFocus onChange={(event) => onTitleChange(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter' && title.trim()) onConfirm() }} value={title} /><DialogFooter><Button disabled={isPending} onClick={() => onOpenChange(false)} variant="outline">{t('common:actions.cancel')}</Button><Button disabled={isPending || !title.trim()} onClick={onConfirm}>{isPending ? t('analysis:editor.saving') : t('common:actions.save')}</Button></DialogFooter></DialogContent></Dialog>
}

function emptyAnalysisLayoutProps(beginPrompt: string) {
  return {
    onBeforeNavigate: () => undefined,
    tabs: <section className="grid h-full place-items-center bg-card p-6 text-sm text-muted-foreground">{beginPrompt}</section>,
    editor: <section className="grid h-full place-items-center bg-background p-7 text-center text-sm text-muted-foreground"><div><FileInput className="mx-auto mb-3 size-6 text-primary" /><p>{IMPORT_FILE_DESCRIPTION}</p></div></section>,
    content: <div className="grid h-full place-items-center p-6 text-sm text-muted-foreground"><Sparkles />{beginPrompt}</div>,
  }
}

export function EmptyAnalysis() {
  const { t } = useTranslation(['analysis', 'importExport'])
  return <AnalysisLayout {...emptyAnalysisLayoutProps(t('importExport:import.begin'))} />
}

function downloadExport(filename: string, content: string, type: string): void {
  const url = URL.createObjectURL(new Blob([content], { type }))
  const anchor = window.document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  URL.revokeObjectURL(url)
}

function ExportDialog({ document, onOpenChange, open }: { document: DocumentDetail; onOpenChange: (open: boolean) => void; open: boolean }) {
  const { t } = useTranslation(['common', 'importExport'])
  const nativeAvailable = canExportNative(document)
  const [saving, setSaving] = useState(false)
  const exportDocument = async (format: 'fountain' | 'json', content: string, mime: string) => {
    const filename = exportFilename(document.title, format)
    if (window.narravantDesktop) {
      setSaving(true)
      try {
        const result = await window.narravantDesktop.exportDocument(filename, format, content)
        if (result === 'cancelled') return
        if (result !== 'saved') throw new Error('Export failed')
      } catch {
        toast.error(t('importExport:export.failed'))
        return
      } finally {
        setSaving(false)
      }
    } else {
      downloadExport(filename, content, mime)
    }
    onOpenChange(false)
  }
  return <Dialog onOpenChange={onOpenChange} open={open}><DialogContent><DialogHeader><DialogTitle>{t('importExport:export.title')}</DialogTitle><DialogDescription>{t('importExport:export.description')}</DialogDescription></DialogHeader><div className="grid gap-3"><Button disabled={saving} onClick={() => { void exportDocument('fountain', document.source_fountain, 'text/plain;charset=utf-8') }} variant="outline">{t('importExport:export.fountain')}</Button><Tooltip><TooltipTrigger asChild><span><Button className="w-full" disabled={!nativeAvailable || saving} onClick={() => { void exportDocument('json', `${JSON.stringify(serializeNativeJson(document), null, 2)}\n`, 'application/json;charset=utf-8') }} variant="outline">{t('importExport:export.native')}</Button></span></TooltipTrigger>{!nativeAvailable && <TooltipContent>{t('importExport:export.nativeUnavailable')}</TooltipContent>}</Tooltip></div><DialogFooter><Button onClick={() => onOpenChange(false)} variant="ghost">{t('common:actions.close')}</Button></DialogFooter></DialogContent></Dialog>
}

interface EditorPaneProps {
  activeScene?: Scene
  editable: boolean
  isPlaybackActive: boolean
  isSaving: boolean
  onChange: (text: string) => void
  onCursorPositionChange: (position: PlaybackStartPosition | undefined) => void
  onSave: () => void
  player?: (onPositionChange: (position: PlaybackStartPosition | undefined) => void) => React.ReactNode
  saveEnabled: boolean
  sceneJumpVersion: number
  value: string
}

function EditorPane({ activeScene, editable, isPlaybackActive, isSaving, onChange, onCursorPositionChange, onSave, player, saveEnabled, sceneJumpVersion, value }: EditorPaneProps) {
  const { t } = useTranslation(['analysis', 'common'])
  // 発話ごとの位置更新で、一覧・分析欄を含むAnalysisPage全体を再描画しない。
  const [playbackPosition, setPlaybackPosition] = useState<PlaybackStartPosition>()
  const updatePlaybackPosition = useCallback((position: PlaybackStartPosition | undefined) => {
    setPlaybackPosition((current) => current?.sceneNumber === position?.sceneNumber
      && current?.utteranceIndex === position?.utteranceIndex
      && current?.sourceOffset === position?.sourceOffset ? current : position)
  }, [])
  const [searchOpen, setSearchOpen] = useState(false)
  const searchLabel = useLocale().locale === 'ja' ? '検索・置換' : 'Find and Replace'
  const textAreaRef = useRef<HTMLTextAreaElement>(null)
  const lookupUtterance = useMemo(() => createUtteranceRangeLookup(value), [value])
  const sceneCount = useMemo(() => countSceneHeadings(value), [value])
  useLayoutEffect(() => {
    const element = textAreaRef.current
    return () => { if (element) clearTextRangeMeasurement(element) }
  }, [value, editable])
  const valueRef = useRef(value)
  const lastPlaybackRangeRef = useRef<{ source: string; start: number; end: number } | undefined>(undefined)
  useEffect(() => {
    valueRef.current = value
  }, [value])
  useEffect(() => {
    const source = valueRef.current
    const sceneRange = activeScene ? sceneHeadingRange(source, activeScene.scene_number) : undefined
    const element = textAreaRef.current
    if (!sceneRange || !element) return
    element.focus({ preventScroll: true })
    element.setSelectionRange(sceneRange.start, sceneRange.end)
    scrollTextRangeIntoView(element, source, sceneRange)
  }, [activeScene, sceneJumpVersion])
  useEffect(() => {
    const source = valueRef.current
    const element = textAreaRef.current
    if (!isPlaybackActive || !playbackPosition || !element) {
      lastPlaybackRangeRef.current = undefined
      return
    }
    const range = lookupUtterance(playbackPosition.sceneNumber, playbackPosition.utteranceIndex, playbackPosition.sourceOffset)
    if (!range) return
    // 同じ発話のPCMごとに再選択・再スクロールしない。
    const previous = lastPlaybackRangeRef.current
    if (previous?.source === source && previous.start === range.start && previous.end === range.end) return
    element.focus({ preventScroll: true })
    element.setSelectionRange(range.start, range.end)
    scrollTextRangeIntoView(element, source, range)
    lastPlaybackRangeRef.current = { source, ...range }
  }, [isPlaybackActive, playbackPosition, lookupUtterance])
  const updateCursorPosition = (source: string, cursorOffset: number) => {
    if (!editable) return
    onCursorPositionChange(playbackStartAtOffset(source, cursorOffset))
  }
  const history = useScriptHistory(textAreaRef, value, editable && !isSaving, onChange, updateCursorPosition)
  return <section className="flex h-full flex-col">{player && <div className="border-b p-2">{player(updatePlaybackPosition)}</div>}
    {searchOpen && !isPlaybackActive && <ScriptSearch
      editor={textAreaRef} value={value} editable={editable && !isSaving} onReplace={history.replace} onPosition={updateCursorPosition}
      onClose={() => { setSearchOpen(false); textAreaRef.current?.focus() }} />}
    <div className="relative flex min-h-0 flex-1">
      <ScriptContextMenu editor={textAreaRef} history={history} editable={editable && !isSaving}>
        <Textarea aria-label={t('analysis:editor.scriptBody')} className="min-h-0 flex-1 resize-none rounded-none border-0 bg-background p-7 font-mono text-sm leading-7 shadow-none focus-visible:ring-0"
          ref={textAreaRef} value={value} readOnly={!editable || isSaving}
          onChange={event => history.inputChanged(event.currentTarget, (event.nativeEvent as InputEvent).inputType)}
          onCompositionStart={event => history.compositionStart(event.currentTarget)}
          onCompositionEnd={event => history.compositionEnd(event.currentTarget)}
          onFocus={history.syncMenu} onBlur={history.blur}
          onClick={event => updateCursorPosition(value, event.currentTarget.selectionStart)}
          onKeyDown={event => {
            if (!isPlaybackActive && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f') {
              event.preventDefault()
              setSearchOpen(true)
            } else if (searchOpen && event.key === 'Escape' && !event.nativeEvent.isComposing) {
              setSearchOpen(false)
            } else if (!editable) event.preventDefault()
            else history.keyDown(event)
          }}
          onKeyUp={event => updateCursorPosition(value, event.currentTarget.selectionStart)}
          onMouseDown={event => { if (!editable) event.preventDefault() }}
          onSelect={event => updateCursorPosition(value, event.currentTarget.selectionStart)} />
      </ScriptContextMenu>
    </div>
    <div className="grid shrink-0 grid-cols-3 items-center border-t bg-card p-3"><span className="text-xs text-muted-foreground">{t('analysis:sceneCount', { count: sceneCount })}</span><Button className="justify-self-center" disabled={!saveEnabled || isSaving} onClick={onSave} size="sm" variant="outline"><Save />{isSaving ? t('analysis:editor.saving') : t('common:actions.save')}</Button>
    <Button size="sm" variant="ghost" className="justify-self-end" disabled={isPlaybackActive}
      aria-label={searchLabel} title={searchLabel} aria-expanded={searchOpen && !isPlaybackActive}
      onClick={() => setSearchOpen(open => !open)}><Search /><span className="hidden xl:inline">{searchLabel}</span></Button>
    </div></section>
}
function ReanalyzeDialog({ isPending, onConfirm, onOpenChange, open }: { isPending: boolean; onConfirm: () => void; onOpenChange: (open: boolean) => void; open: boolean }) {
  const { t } = useTranslation(['analysis', 'common'])
  return (
    <Dialog onOpenChange={onOpenChange} open={open}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('analysis:dialogs.reanalyzeTitle')}</DialogTitle>
        </DialogHeader>
        <DialogFooter>
          <Button onClick={() => onOpenChange(false)} variant="outline">{t('common:actions.cancel')}</Button>
          <Button disabled={isPending} onClick={onConfirm}>
            {isPending ? t('analysis:dialogs.reanalyzeStarting') : t('common:actions.reanalyze')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
