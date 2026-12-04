import { ChevronDown, Library, LoaderCircle, MoreHorizontal, Play, Plus, Sparkles, Trash2 } from 'lucide-react'
import type { ReactNode } from 'react'
import type { TFunction } from 'i18next'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { VOICE_BATCH_RETRY_BACKOFF_MS } from '@/config/narravant'
import type { Character, DocumentDetail, IdentifiedTurningPoint, NotApplicableTurningPoint, TurningPoint } from '@/api/contracts'
import { createVoice, getVoice, type VoiceSummary } from '@/api/voices'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { useVoicePreview } from './use-voice-preview'
import { firstUtteranceLine, narratorSpeakerName, spokenCharacterNames } from './fountain-scenes'
import { charactersWithSpokenCues, upsertVoiceAssignment, voiceIdForSpeaker, voiceLibraryKey, type VoiceAssignment } from './voice-assignments'
import { voiceCreationFailure, type VoiceCreationFailure } from './voice-creation-errors'
import { AssignedVoiceLabel } from './AssignedVoiceLabel'
import { useVoiceLibrary } from './VoiceLibraryProvider'
import { VoiceLibraryDialog } from './VoiceLibraryDialog'
import { useEditorVoiceDraft } from './use-editor-voice-draft'
import { useDesktopCloseGuard } from '@/desktop/close'
import { isGeminiAccessError, localizeUiError, toUiError } from '@/i18n/errors'

export type EditableSection = 'character' | 'narrator' | 'turning_point' | 'synopsis' | undefined

const TURNING_POINT_KEYS = ['opportunity', 'changeOfPlans', 'pointOfNoReturn', 'majorSetback', 'climax'] as const
const tpLabel = (translate: (key: string) => string, tp: TurningPoint) => {
  const key = TURNING_POINT_KEYS[tp.tp_number - 1]
  return key ? translate(`turningPoints.${key}`) : tp.label
}

export type AnalysisDraftUpdate = Partial<Pick<DocumentDetail, 'analysis' | 'emotion_arc' | 'metadata' | 'title' | 'narrator' | 'voice_assignments' | 'pronunciation_dictionary' | 'source_fountain'>>

type VoiceGenerationProgress = { current: number; speaker: string; total: number; retrying?: boolean }
type VoiceBatchResult = { generated: string[]; failed: VoiceCreationFailure[] }

function waitForVoiceBatchRetry(signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.resolve()
  return new Promise((resolve) => {
    const finish = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    const timer = setTimeout(finish, VOICE_BATCH_RETRY_BACKOFF_MS)
    signal.addEventListener('abort', finish, { once: true })
  })
}

function unavailableVoiceSummary(voiceId: string): VoiceSummary {
  return {
    voice_id: voiceId,
    speaker_label: null,
    voice_traits: null,
    language_code: null,
    created_at: null,
    created_at_source: 'unknown',
    expire_time: null,
    // Direct 404s also hide voices owned by someone else. Only a library
    // response can confirm that a voice is missing for this owner.
    availability: 'unknown',
    expiry_state: 'stale',
    last_checked_at: null,
    usage_count: null,
  }
}

export interface AnalysisContentProps {
  document: DocumentDetail
  isDraft?: boolean
  onDraftChange?: (update: AnalysisDraftUpdate) => void
  titleMode: 'editable' | 'readonly'
  onInteractionStateChange?: (state: { documentId: string; busy: boolean; editorOpen: boolean }) => void
}

// Right pane: Characters (including the Narrator as an assignable speaker) plus
// voice generation controls.
export function AnalysisContent({ document, isDraft = false, onDraftChange, titleMode, onInteractionStateChange }: AnalysisContentProps) {
  const { t } = useTranslation(['analysis', 'common', 'errors'])
  const { t: tErrors } = useTranslation('errors')
  const desktop = Boolean(window.narravantDesktop)
  const characters = useMemo(() => charactersWithSpokenCues(document), [document])
  const [editor, setEditor] = useState<EditableSection>()
  const [characterIndex, setCharacterIndex] = useState<number>()
  const [charactersDraft, setCharactersDraft] = useState<Character[]>(characters)
  const [characterNameError, setCharacterNameError] = useState(false)
  const [addCharacterOpen, setAddCharacterOpen] = useState(false)
  const [newCharacterName, setNewCharacterName] = useState('')
  const [deleteCharacterName, setDeleteCharacterName] = useState<string>()
  const [narratorDraft, setNarratorDraft] = useState('')
  const [generatingAll, setGeneratingAll] = useState(false)
  const voiceBatchController = useRef<AbortController | undefined>(undefined)
  const [voiceBatchResult, setVoiceBatchResult] = useState<VoiceBatchResult>()
  const [batchDocumentId, setBatchDocumentId] = useState(document.document_id)
  useEffect(() => () => {
    voiceBatchController.current?.abort()
    voiceBatchController.current = undefined
  }, [document.document_id])
  const [editorVoiceBusy, setEditorVoiceBusy] = useState(false)
  const [voiceGenerationProgress, setVoiceGenerationProgress] = useState<VoiceGenerationProgress>()
  const [limitExceeded, setLimitExceeded] = useState(false)
  const [voiceCreationFailureState, setVoiceCreationFailureState] = useState<VoiceCreationFailure>()
  const { voicesById: voiceStates, openManagement, mergeVoices: updateVoiceStates, markDeleted: markVoiceDeleted, rememberCreatedVoice } = useVoiceLibrary()
  const [checkingAssignedVoices, setCheckingAssignedVoices] = useState(false)
  if (batchDocumentId !== document.document_id) {
    setBatchDocumentId(document.document_id)
    setGeneratingAll(false)
    setVoiceGenerationProgress(undefined)
    setVoiceBatchResult(undefined)
  }
  const assignedVoiceIdsKey = useMemo(() => {
    const ids = (document.voice_assignments ?? [])
      .map((assignment) => assignment.voice_id)
      .filter((voiceId): voiceId is string => typeof voiceId === 'string')
      .map(voiceLibraryKey)
      .filter((voiceId) => /^voice_[A-Za-z0-9_-]+$/.test(voiceId))
    return [...new Set(ids)].sort().join('\n')
  }, [document.voice_assignments])
  const assignedVoiceIds = assignedVoiceIdsKey ? assignedVoiceIdsKey.split('\n') : []
  const voiceStatusLoading = !desktop && assignedVoiceIds.length > 0
    && (checkingAssignedVoices || assignedVoiceIds.some((voiceId) => !voiceStates[voiceId]))
  const voiceStatusNeedsRetry = !desktop && assignedVoiceIds.some((voiceId) => {
    const voice = voiceStates[voiceId]
    return Boolean(voice && !voiceCanBeUsed(voice) && voice.availability !== 'missing' && voice.expiry_state !== 'expired')
  })
  const canEdit = titleMode === 'editable' && Boolean(onDraftChange)
  const editorOpen = editor !== undefined || addCharacterOpen || Boolean(deleteCharacterName)
  useDesktopCloseGuard(editorOpen && canEdit ? 'draft' : undefined)
  useDesktopCloseGuard(generatingAll ? 'busy' : undefined)
  useEffect(() => { onInteractionStateChange?.({ documentId: document.document_id, busy: generatingAll || editorVoiceBusy, editorOpen }) }, [document.document_id, generatingAll, editorVoiceBusy, editorOpen, onInteractionStateChange])
  const narratorTraits = document.narrator?.voice_traits ?? ''
  const assignments = document.voice_assignments ?? []

  const persistAssignments = (next: VoiceAssignment[]) => {
    onDraftChange?.({ voice_assignments: next })
  }


  useEffect(() => {
    const voiceIds = assignedVoiceIdsKey ? assignedVoiceIdsKey.split('\n') : []
    if (desktop || voiceIds.length === 0) return

    let active = true
    // The assignments need a fresh provider check before the bulk action can act on them.
    // oxlint-disable-next-line react/set-state-in-effect
    setCheckingAssignedVoices(true)
    void Promise.all(voiceIds.map(async (voiceId) => {
      try {
        const voice = await getVoice(voiceId)
        return voice.voice_id === voiceId ? voice : unavailableVoiceSummary(voiceId)
      } catch {
        return unavailableVoiceSummary(voiceId)
      }
    })).then((voices) => {
      if (active) {
        updateVoiceStates(voices)
        setCheckingAssignedVoices(false)
      }
    })

    return () => {
      active = false
    }
  }, [assignedVoiceIdsKey, desktop, updateVoiceStates])


  const openCharacterEditor = (index: number) => {
    setCharactersDraft(characters)
    setCharacterIndex(index)
    setCharacterNameError(false)
    setEditor('character')
  }
  const openNarratorEditor = () => {
    setNarratorDraft(narratorTraits)
    setEditor('narrator')
  }
  const apply = (voiceAssignment?: VoiceAssignment) => {
    const voiceUpdate = voiceAssignment ? { voice_assignments: upsertVoiceAssignment(assignments, voiceAssignment) } : {}
    if (editor === 'narrator') {
      onDraftChange?.({ narrator: { ...document.narrator, voice_traits: narratorDraft }, ...voiceUpdate })
    }
    if (editor === 'character' && characterIndex !== undefined) {
      const originalName = characters[characterIndex]?.name
      const edited = charactersDraft[characterIndex]
      const editedName = edited?.name.trim()
      if (!originalName || !edited || !editedName || document.analysis.characters.some((item) => item.name === editedName && item.name !== originalName)) {
        setCharacterNameError(true)
        return false
      }
      const registeredIndex = document.analysis.characters.findIndex((item) => item.name === originalName)
      const profile = { ...edited, name: editedName }
      const nextProfiles = [...document.analysis.characters]
      if (registeredIndex === -1) nextProfiles.push(profile)
      else nextProfiles[registeredIndex] = profile
      const emotionCharacters = { ...document.emotion_arc.characters }
      if (originalName && editedName && originalName !== editedName && originalName in emotionCharacters) {
        const arc = emotionCharacters[originalName]
        delete emotionCharacters[originalName]
        emotionCharacters[editedName] = arc
      }
      if (registeredIndex === -1) emotionCharacters[editedName] = Array(document.emotion_arc.valence.length).fill(0)
      onDraftChange?.({
        ...voiceUpdate,
        analysis: { ...document.analysis, characters: nextProfiles },
        emotion_arc: { ...document.emotion_arc, characters: emotionCharacters },
      })
    }
    setEditor(undefined)
    setCharacterIndex(undefined)
    return true
  }

  const commitNewCharacter = () => {
    const name = newCharacterName.trim()
    if (!name || document.analysis.characters.some((character) => character.name === name)) {
      setCharacterNameError(true)
      return
    }
    addCharacter({
      name,
      external_goal: null,
      internal_need: null,
      fear_or_cost: null,
      obstacle: null,
      choice: null,
      agency: null,
      goal_to_outcome: null,
      related_turning_points: [],
      voice_traits: '',
    })
    setNewCharacterName('')
    setCharacterNameError(false)
    setAddCharacterOpen(false)
  }

  const addCharacter = (character: Character) => {
    const name = character.name.trim()
    if (!name || document.analysis.characters.some((item) => item.name === name)) return
    onDraftChange?.({
      analysis: { ...document.analysis, characters: [...document.analysis.characters, { ...character, name }] },
      emotion_arc: {
        ...document.emotion_arc,
        characters: { ...document.emotion_arc.characters, [name]: Array(document.emotion_arc.valence.length).fill(0) },
      },
    })
  }

  const removeCharacter = (name: string) => {
    const emotionCharacters = { ...document.emotion_arc.characters }
    delete emotionCharacters[name]
    onDraftChange?.({
      analysis: { ...document.analysis, characters: document.analysis.characters.filter((character) => character.name !== name) },
      emotion_arc: { ...document.emotion_arc, characters: emotionCharacters },
    })
    setDeleteCharacterName(undefined)
  }

  // Generate voices that are not assigned yet (narrator + characters), keeping
  // each successful result in the unsaved draft before moving to the next one.
  // 各話者を一度再試行し、失敗しても残りの話者を処理する。
  const generateAllVoices = async () => {
    if (generatingAll || voiceBatchController.current || voiceStatusLoading || voiceStatusNeedsRetry) return
    const controller = new AbortController()
    voiceBatchController.current = controller
    setGeneratingAll(true)
    setVoiceBatchResult(undefined)
    const completed: VoiceBatchResult = { generated: [], failed: [] }
    try {
      const states = { ...voiceStates }
      if (desktop && assignedVoiceIds.length > 0) {
        try {
          const checked = await Promise.all(assignedVoiceIds.map((voiceId) => getVoice(voiceId)))
          if (controller.signal.aborted) return
          updateVoiceStates(checked)
          if (checked.some((voice, index) => voice.voice_id !== assignedVoiceIds[index] || (
            !voiceCanBeUsed(voice) && voice.availability !== 'missing' && voice.expiry_state !== 'expired'
          ))) {
            toast.error(t('analysis:voices.assignedVoiceCheckFailed'))
            return
          }
          for (const voice of checked) states[voice.voice_id] = voice
        } catch (error) {
          if (controller.signal.aborted) return
          const detail = toUiError(error, 'HTTP_ERROR')
          toast.error(isGeminiAccessError(detail.code) ? localizeUiError(tErrors, detail).message : t('analysis:voices.assignedVoiceCheckFailed'))
          return
        }
      }
      const spokenNames = new Set(spokenCharacterNames(document.source_fountain))
      const targets = [
        { speaker: narratorSpeakerName(document.source_fountain), voice_traits: narratorTraits },
        ...characters.filter((character) => spokenNames.has(character.name)).map((character) => ({ speaker: character.name, voice_traits: character.voice_traits ?? '' })),
      ].filter((target) => {
        if (!target.voice_traits.trim()) return false
        const assignedId = voiceIdForSpeaker(assignments, target.speaker)
        if (!assignedId) return true
        const state = states[voiceLibraryKey(assignedId)]
        return /^voice_[A-Za-z0-9_-]+$/.test(voiceLibraryKey(assignedId)) && Boolean(state && (state.availability === 'missing' || state.expiry_state === 'expired'))
      })
      if (targets.length === 0) {
        toast.info(t('analysis:voices.allAlreadyGenerated'))
        return
      }
      let next = document.voice_assignments ?? []
      for (const [index, target] of targets.entries()) {
        const input = {
          speaker: target.speaker,
          voice_traits: target.voice_traits,
        }
        for (let attempt = 1; attempt <= 2; attempt += 1) {
          if (controller.signal.aborted) return
          setVoiceGenerationProgress({ current: index + 1, speaker: target.speaker, total: targets.length, retrying: attempt > 1 })
          try {
            const result = isDraft
              ? await createVoice(document.document_id, input, undefined, true)
              : await createVoice(document.document_id, input)
            if (controller.signal.aborted) return
            if (result.registry_sync_pending) toast.warning(t('analysis:voices.registrySyncPending'))
            rememberCreatedVoice(result)
            next = upsertVoiceAssignment(next, { speaker: result.speaker, voice_id: result.voice_id, voice_traits: result.voice_traits })
            persistAssignments(next)
            completed.generated.push(target.speaker)
            break
          } catch (error) {
            if (controller.signal.aborted) return
            const detail = toUiError(error, 'HTTP_ERROR')
            if (isGeminiAccessError(detail.code)) {
              toast.error(localizeUiError(tErrors, detail).message)
              return
            }
            const failure = voiceCreationFailure(error, target.speaker)
            if (attempt === 2 || ['transport_unknown', 'invalid_response', 'unknown'].includes(failure.reason)) {
              completed.failed.push(failure)
              break
            }
            setVoiceGenerationProgress({ current: index + 1, speaker: target.speaker, total: targets.length, retrying: true })
            await waitForVoiceBatchRetry(controller.signal)
          }
        }
      }
      if (!controller.signal.aborted) setVoiceBatchResult(completed)
    } finally {
      if (voiceBatchController.current === controller) {
        voiceBatchController.current = undefined
        setGeneratingAll(false)
        setVoiceGenerationProgress(undefined)
      }
    }
  }

  return <div className="flex h-full min-h-0 flex-col">
    <section className="flex min-h-0 flex-1 flex-col rounded-md border bg-background">
      <div className="sticky top-0 z-10 flex shrink-0 items-center justify-between gap-2 border-b bg-background p-4">
        <div>
          <h2 className="text-sm font-semibold">{t('analysis:sections.characters')}</h2>
          {voiceGenerationProgress && <p aria-live="polite" className="mt-1 text-xs text-muted-foreground" role="status">{t(voiceGenerationProgress.retrying ? 'analysis:voices.retryProgress' : 'analysis:voices.generationProgress', voiceGenerationProgress)}</p>}
          {voiceStatusLoading && <p aria-live="polite" className="mt-1 text-xs text-muted-foreground" role="status">{t('analysis:voices.assignedVoiceChecking')}</p>}
          {voiceStatusNeedsRetry && <p aria-live="polite" className="mt-1 text-xs text-destructive" role="status">{t('analysis:voices.assignedVoiceCheckFailed')}</p>}
        </div>
        <div className="flex items-center justify-end">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button aria-label={t('analysis:voices.actionsMenu')} size="icon" variant="ghost"><MoreHorizontal /></Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-56">
              {canEdit && <>
                <DropdownMenuItem onSelect={() => setAddCharacterOpen(true)}><Plus />{t('analysis:characterManagement.add')}</DropdownMenuItem>
                <DropdownMenuItem disabled={generatingAll || voiceStatusLoading || voiceStatusNeedsRetry} onSelect={() => { void generateAllVoices() }}>
                  {generatingAll ? <LoaderCircle className="animate-spin" /> : <Sparkles />}{generatingAll ? t('analysis:voices.generating') : t('analysis:voices.generateAll')}
                </DropdownMenuItem>
              </>}
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto"><div className="space-y-4 p-4">
        <NarratorSummary voiceId={voiceIdForSpeaker(assignments, narratorSpeakerName(document.source_fountain))} canEdit={canEdit} onEdit={openNarratorEditor} voiceTraits={narratorTraits} />
        {characters.map((character, index) => {
          const registered = document.analysis.characters.some((item) => item.name === character.name)
          return <div className="flex items-start gap-2" key={character.name}><div className="min-w-0 flex-1"><CharacterSummary voiceId={voiceIdForSpeaker(assignments, character.name)} canEdit={canEdit} character={character} onEdit={() => openCharacterEditor(index)} /></div>{canEdit && registered && <Button aria-label={t('analysis:characterManagement.delete', { name: character.name })} className="mt-1 shrink-0" onClick={() => setDeleteCharacterName(character.name)} size="icon" variant="ghost"><Trash2 className="text-destructive" /></Button>}{canEdit && !registered && <div className="mt-1 flex shrink-0 flex-col items-end gap-1"><span className="text-[10px] text-muted-foreground">{t('analysis:characterManagement.unregistered')}</span><Button onClick={() => addCharacter(character)} size="sm" variant="outline">{t('analysis:characterManagement.register')}</Button></div>}</div>
        })}
      </div></div>
    </section>
    <AnalysisEditorDialog
      key={`${editor ?? 'closed'}-${characterIndex ?? ''}`}
      canEdit={canEdit}
      character={editor === 'narrator' ? undefined : characterIndex === undefined ? undefined : charactersDraft[characterIndex]}
      characterNameError={characterNameError}
      documentId={document.document_id}
      documentTitle={document.title}
      isDraft={isDraft}
      editor={editor}
      narratorTraits={narratorDraft}
      onBusyChange={setEditorVoiceBusy}
      onCharacterChange={(value) => { setCharacterNameError(false); if (characterIndex !== undefined) setCharactersDraft(charactersDraft.map((character, index) => index === characterIndex ? value : character)) }}
      onNarratorChange={setNarratorDraft}
      onOpenChange={(open) => { if (!open) { setEditor(undefined); setCharacterIndex(undefined) } }}
      onSave={apply}
      onSynopsisChange={() => undefined}
      onTurningPointChange={() => undefined}
      onVoiceCreationFailed={setVoiceCreationFailureState}
      onVoiceLimitExceeded={() => setLimitExceeded(true)}
      onVoiceDeleted={markVoiceDeleted}
      onVoicesChange={updateVoiceStates}
      sourceFountain={document.source_fountain}
      synopsis=""
      tp={undefined}
      voiceAssignments={assignments}
      voiceStates={voiceStates}
    />
    <VoiceBatchResultDialog result={voiceBatchResult} onClose={() => setVoiceBatchResult(undefined)} onManage={() => { setVoiceBatchResult(undefined); openManagement() }} />
    <VoiceLimitDialog onManage={() => openManagement()} onOpenChange={setLimitExceeded} open={limitExceeded} />
    <VoiceCreationFailureDialog failure={voiceCreationFailureState} onOpenChange={(open) => { if (!open) setVoiceCreationFailureState(undefined) }} />
    <Dialog onOpenChange={(open) => { setAddCharacterOpen(open); if (!open) { setNewCharacterName(''); setCharacterNameError(false) } }} open={addCharacterOpen}>
      <DialogContent><DialogHeader><DialogTitle>{t('analysis:characterManagement.add')}</DialogTitle></DialogHeader><label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.name')}<Input aria-label={t('analysis:characterManagement.nameInput')} autoFocus onChange={(event) => { setNewCharacterName(event.target.value); setCharacterNameError(false) }} value={newCharacterName} /></label>{characterNameError && <p className="text-sm text-destructive" role="alert">{t('analysis:characterManagement.invalidName')}</p>}<DialogFooter><Button onClick={() => setAddCharacterOpen(false)} variant="outline">{t('common:actions.cancel')}</Button><Button onClick={commitNewCharacter}>{t('common:actions.add')}</Button></DialogFooter></DialogContent>
    </Dialog>
    <AlertDialog onOpenChange={(open) => { if (!open) setDeleteCharacterName(undefined) }} open={Boolean(deleteCharacterName)}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:characterManagement.deleteTitle')}</AlertDialogTitle><AlertDialogDescription>{t('analysis:characterManagement.deleteDescription', { name: deleteCharacterName ?? '' })}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>{t('common:actions.cancel')}</AlertDialogCancel><AlertDialogAction onClick={() => deleteCharacterName && removeCharacter(deleteCharacterName)}>{t('common:actions.delete')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
  </div>
}

export function AnalysisCollapsible({ children, defaultOpen = true, onEdit, title }: { children: ReactNode; defaultOpen?: boolean; onEdit?: () => void; title: string }) {
  const [open, setOpen] = useState(defaultOpen)
  return <Collapsible className="rounded-md border bg-background" onOpenChange={setOpen} open={open}><CollapsibleTrigger asChild><button className="flex w-full items-center justify-between p-4 text-left hover:bg-accent/40" type="button"><h2 className="text-sm font-semibold">{title}</h2><ChevronDown className={`size-4 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} /></button></CollapsibleTrigger><CollapsibleContent><div className="border-t p-4">{onEdit ? <button className="block w-full text-left" onClick={onEdit} type="button">{children}</button> : children}</div></CollapsibleContent></Collapsible>
}

function AnalysisCharacterItem({ label, value }: { label: string; value?: string | null }) {
  if (!value?.trim()) return null
  return <div><dt className="text-xs font-medium text-muted-foreground">{label}</dt><dd className="mt-1 leading-6 text-muted-foreground">{value}</dd></div>
}

function NotApplicableTurningPointSummary({ tp }: { tp: NotApplicableTurningPoint }) {
  const { t } = useTranslation('analysis')
  return (
    <div className="rounded-md border bg-background p-3">
      <div className="flex items-center justify-between">
        <span className="flex items-center gap-2 text-sm font-medium">
          TP{tp.tp_number}：{tpLabel(t as unknown as (key: string) => string, tp)}
          <Badge variant="secondary">{t('turningPoints.notApplicable')}</Badge>
        </span>
      </div>
      <p className="mt-2 text-sm text-muted-foreground">{tp.reason}</p>
    </div>
  )
}

function IdentifiedTurningPointSummary({ canEdit, tp, onEdit }: { canEdit: boolean; tp: IdentifiedTurningPoint; onEdit: () => void }) {
  const { t } = useTranslation('analysis')
  const [open, setOpen] = useState(false)
  const content = (
    <dl className="space-y-2 text-sm">
      <AnalysisCharacterItem label={t('attributes.storyChange')} value={tp.change} />
      {(tp.involved_characters ?? []).map((person) => (
        <div className="rounded-md border p-2" key={`${tp.tp_number}-${person.name}`}>
          <p className="text-sm font-medium">{person.name}</p>
          <AnalysisCharacterItem label={t('attributes.goal')} value={person.goal} />
          <AnalysisCharacterItem label={t('attributes.conflict')} value={person.conflict} />
          <AnalysisCharacterItem label={t('attributes.choice')} value={person.choice} />
          <AnalysisCharacterItem label={t('attributes.action')} value={person.action} />
          <AnalysisCharacterItem label={t('attributes.change')} value={person.change} />
        </div>
      ))}
    </dl>
  )
  return (
    <Collapsible className="rounded-md border bg-background" onOpenChange={setOpen} open={open}>
      <CollapsibleTrigger asChild>
        <button aria-label={t('turningPoints.open', { number: tp.tp_number })} className="flex w-full items-center justify-between p-3 text-left hover:bg-accent/40" type="button">
          <span className="flex items-center gap-2 text-sm font-medium">
            TP{tp.tp_number}：{tpLabel(t as unknown as (key: string) => string, tp)}
            <Badge variant="outline">{t('turningPoints.scene', { count: tp.scene_number })}</Badge>
          </span>
          <ChevronDown className={`size-4 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} />
        </button>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <button aria-label={t(canEdit ? 'turningPoints.edit' : 'turningPoints.view', { number: tp.tp_number })} className="block w-full border-t p-3 text-left hover:bg-accent/40" onClick={onEdit} type="button">
          {content}
        </button>
      </CollapsibleContent>
    </Collapsible>
  )
}

export function TurningPointSummary({ canEdit, tp, onEdit }: { canEdit: boolean; tp: TurningPoint; onEdit: () => void }) {
  if (tp.availability === 'not_applicable') {
    return <NotApplicableTurningPointSummary tp={tp} />
  }
  return <IdentifiedTurningPointSummary canEdit={canEdit} onEdit={onEdit} tp={tp} />
}

function NarratorSummary({ canEdit, onEdit, voiceTraits, voiceId }: { canEdit: boolean; onEdit: () => void; voiceTraits: string; voiceId?: string }) {
  const { t } = useTranslation('analysis')
  const [open, setOpen] = useState(false)
  const label = t('sections.narrator')
  return <Collapsible className="rounded-md border bg-background" onOpenChange={setOpen} open={open}><CollapsibleTrigger asChild><button aria-label={t('a11y.expand', { label })} className="flex w-full items-center justify-between p-3 text-left hover:bg-accent/40" type="button"><span className="flex min-w-0 flex-wrap items-center gap-2 text-sm font-medium">{label}<AssignedVoiceLabel voiceId={voiceId} /></span><ChevronDown className={`size-4 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} /></button></CollapsibleTrigger><CollapsibleContent><button aria-label={t(canEdit ? 'a11y.edit' : 'a11y.view', { label })} className="block w-full border-t p-3 text-left hover:bg-accent/40" onClick={onEdit} type="button"><dl className="space-y-2 text-sm"><AnalysisCharacterItem label={t('attributes.voiceTraits')} value={voiceTraits || null} /></dl></button></CollapsibleContent></Collapsible>
}

function CharacterSummary({ canEdit, character, onEdit, voiceId }: { canEdit: boolean; character: Character; onEdit: () => void; voiceId?: string }) {
  const { t } = useTranslation('analysis')
  const [open, setOpen] = useState(false)
  // 編集可否だけの変化で、閉じた人物欄の見出しを組み立て直さない。
  const header = useMemo(() => {
    const related = character.related_turning_points ?? []
    return <CollapsibleTrigger asChild><button aria-label={t('a11y.expand', { label: character.name })} className="flex w-full items-center justify-between p-3 text-left hover:bg-accent/40" type="button"><span className="flex min-w-0 flex-wrap items-center gap-2 text-sm font-medium">{character.name}<AssignedVoiceLabel voiceId={voiceId} />{related.length > 0 && <Badge variant="outline">TP{related.join('・TP')}</Badge>}</span><ChevronDown className={`size-4 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} /></button></CollapsibleTrigger>
  }, [character, open, t, voiceId])
  return <Collapsible className="rounded-md border bg-background" onOpenChange={setOpen} open={open}>{header}<CollapsibleContent><button aria-label={t(canEdit ? 'a11y.edit' : 'a11y.view', { label: character.name })} className="block w-full border-t p-3 text-left hover:bg-accent/40" onClick={onEdit} type="button"><CharacterDetails character={character} /></button></CollapsibleContent></Collapsible>
}

function CharacterDetails({ character }: { character: Character }) {
  const { t } = useTranslation('analysis')
  return <dl className="space-y-2 text-sm"><AnalysisCharacterItem label={t('attributes.voiceTraits')} value={character.voice_traits} /><AnalysisCharacterItem label={t('attributes.externalGoal')} value={character.external_goal} /><AnalysisCharacterItem label={t('attributes.internalNeed')} value={character.internal_need} /><AnalysisCharacterItem label={t('attributes.fearCost')} value={character.fear_or_cost} /><AnalysisCharacterItem label={t('attributes.obstacle')} value={character.obstacle} /><AnalysisCharacterItem label={t('attributes.choice')} value={character.choice} /><AnalysisCharacterItem label={t('attributes.agency')} value={character.agency} /><AnalysisCharacterItem label={t('attributes.goalOutcome')} value={character.goal_to_outcome} /></dl>
}

export interface AnalysisEditorDialogProps {
  onBusyChange?: (busy: boolean) => void
  canEdit: boolean
  character?: Character
  characterNameError?: boolean
  documentId: string
  documentTitle: string
  isDraft: boolean
  editor: EditableSection
  narratorTraits: string
  onCharacterChange: (value: Character) => void
  onNarratorChange: (value: string) => void
  onOpenChange: (open: boolean) => void
  onSave: (assignment?: VoiceAssignment) => boolean | void
  onSynopsisChange: (value: string) => void
  onTurningPointChange: (value: TurningPoint) => void
  onVoiceCreationFailed?: (failure: VoiceCreationFailure) => void
  onVoiceLimitExceeded: () => void
  onVoicesChange?: (voices: VoiceSummary[]) => void
  onVoiceDeleted?: (voice: VoiceSummary) => void
  sourceFountain: string
  synopsis: string
  tp?: TurningPoint
  voiceAssignments: VoiceAssignment[]
  voiceStates?: Record<string, VoiceSummary>
}

export function AnalysisEditorDialog({ onBusyChange, canEdit, character, characterNameError = false, documentId, documentTitle, isDraft, editor, narratorTraits, onCharacterChange, onNarratorChange, onOpenChange, onSave, onSynopsisChange, synopsis, tp, onTurningPointChange, onVoiceCreationFailed = () => undefined, onVoiceLimitExceeded, onVoicesChange = () => undefined, onVoiceDeleted = () => undefined, sourceFountain, voiceAssignments, voiceStates = {} }: AnalysisEditorDialogProps) {
  const { t } = useTranslation(['analysis', 'common'])
  const [tpTab, setTpTab] = useState(0)
  const voiceDraft = useEditorVoiceDraft({
    assignments: voiceAssignments, documentId, documentTitle, isDraft,
    onCreationFailed: onVoiceCreationFailed,
    onLimitExceeded: onVoiceLimitExceeded,
    onDeleted: (voiceId) => onVoiceDeleted(unavailableVoiceSummary(voiceId)),
  })
  useEffect(() => { onBusyChange?.(voiceDraft.busy) }, [voiceDraft.busy, onBusyChange])
  useDesktopCloseGuard(
    editor !== undefined && (voiceDraft.pending || voiceDraft.busy) ? 'voice' : undefined,
    undefined,
    async () => {
      let cancelled = false
      await voiceDraft.cancel(() => { cancelled = true; onOpenChange(false) })
      return cancelled
    },
  )
  const closeEditor = (open: boolean) => {
    if (!open) void voiceDraft.cancel(() => onOpenChange(false))
  }
  const invalidPending = voiceDraft.pending?.voice_id && voiceStates[voiceLibraryKey(voiceDraft.pending.voice_id)]
  const pendingUnavailable = Boolean(invalidPending && !voiceCanBeUsed(invalidPending))
  const saveEditor = () => { if (!pendingUnavailable) voiceDraft.save(onSave) }
  const handleDeletedVoice = (voice: VoiceSummary) => {
    voiceDraft.forgetDeleted(voice.voice_id)
    onVoiceDeleted(voice)
  }
  const updateCharacter = (field: 'voice_traits' | 'external_goal' | 'internal_need' | 'fear_or_cost' | 'obstacle' | 'choice' | 'agency' | 'goal_to_outcome' | 'name', value: string) => character && onCharacterChange({ ...character, [field]: value })
  const toggleTurningPoint = (tpNumber: number) => {
    if (!character) return
    const current = character.related_turning_points ?? []
    const related = current.includes(tpNumber)
      ? current.filter((item) => item !== tpNumber)
      : [...current, tpNumber].sort((a, b) => a - b)
    onCharacterChange({ ...character, related_turning_points: related })
  }
  const updatePerson = (index: number, field: 'name' | 'goal' | 'conflict' | 'choice' | 'action' | 'change', value: string) => {
    if (!tp || tp.availability !== 'identified') return
    onTurningPointChange({ ...tp, involved_characters: tp.involved_characters.map((person, personIndex) => personIndex === index ? { ...person, [field]: value } : person) })
  }
  const removePerson = (index: number) => {
    if (!tp || tp.availability !== 'identified') return
    onTurningPointChange({ ...tp, involved_characters: tp.involved_characters.filter((_, personIndex) => personIndex !== index) })
    setTpTab((current) => Math.max(0, Math.min(current, tp.involved_characters.length - 2)))
  }
  const activePersonIndex = tp && tp.availability === 'identified' ? Math.min(tpTab, tp.involved_characters.length - 1) : 0
  const personTabLabel = (name: string, index: number) => name.trim() || `#${index + 1}`
  return <Dialog onOpenChange={closeEditor} open={editor !== undefined}><DialogContent className="sm:max-w-xl">{voiceDraft.error && <p className="text-sm text-destructive" role="alert">{voiceDraft.error}</p>}{voiceDraft.cancelling && <p role="status">{t('analysis:voices.cancellingVoiceChanges')}</p>}{editor === 'synopsis' && <DialogHeader><DialogTitle>{t('analysis:sections.synopsis')}</DialogTitle></DialogHeader>}{editor === 'narrator' && <DialogHeader><DialogTitle>{t('analysis:sections.narrator')}</DialogTitle></DialogHeader>}{editor === 'character' && <DialogTitle className="sr-only">{t('analysis:sections.characters')}</DialogTitle>}{editor === 'turning_point' && tp && <DialogTitle className="sr-only">TP{tp.tp_number}</DialogTitle>}{editor === 'synopsis' && <Textarea aria-label={t('analysis:editor.synopsisAria')} disabled={!canEdit} onChange={(event) => onSynopsisChange(event.target.value)} rows={9} value={synopsis} />}{editor === 'narrator' && <div className="space-y-3"><label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.voiceTraits')}<Textarea aria-label={`${t('analysis:sections.narrator')} ${t('analysis:attributes.voiceTraits')}`} disabled={!canEdit} onChange={(event) => onNarratorChange(event.target.value)} rows={4} value={narratorTraits} /></label><VoiceControls canEdit={canEdit} documentId={documentId} isDraft={isDraft} onGenerate={voiceDraft.generate} onAssign={voiceDraft.assign} busy={voiceDraft.busy} generating={voiceDraft.generating} onVoiceDeleted={handleDeletedVoice} onVoicesChange={onVoicesChange} sourceFountain={sourceFountain} speaker={narratorSpeakerName(sourceFountain)} voiceAssignments={voiceDraft.assignments} voiceState={voiceStates[voiceLibraryKey(voiceIdForSpeaker(voiceDraft.assignments, narratorSpeakerName(sourceFountain)) ?? '')]} voiceTraits={narratorTraits} /></div>}
    {editor === 'turning_point' && tp && tp.availability === 'identified' && <div className="space-y-3"><div className="flex items-center justify-between pr-8"><h3 className="text-sm font-semibold">TP{tp.tp_number}：{tpLabel(t as unknown as (key: string) => string, tp)}</h3><Badge variant="outline">{t('analysis:turningPoints.scene', { count: tp.scene_number })}</Badge></div><label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.storyChange')}<Textarea aria-label={t('analysis:attributes.storyChange')} disabled={!canEdit} onChange={(event) => onTurningPointChange({ ...tp, change: event.target.value })} rows={3} value={tp.change} /></label>{tp.involved_characters.length > 0 && <Tabs onValueChange={(value) => setTpTab(Number(value))} value={String(activePersonIndex)}><TabsList className="w-full justify-start" variant="line">{tp.involved_characters.map((person, index) => <TabsTrigger key={`${tp.tp_number}-${index}`} value={String(index)}>{personTabLabel(person.name, index)}</TabsTrigger>)}</TabsList>{tp.involved_characters.map((person, index) => <TabsContent className="space-y-2" key={`${tp.tp_number}-${index}`} value={String(index)}><label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.name')}<Input aria-label={t('analysis:editor.personName', { count: index + 1 })} disabled={!canEdit} onChange={(event) => updatePerson(index, 'name', event.target.value)} value={person.name} /></label>{(['goal', 'conflict', 'choice', 'action', 'change'] as const).map((field) => <label className="grid gap-1 text-sm font-medium" key={field}>{t(`analysis:attributes.${field}`)}<Textarea aria-label={`${t('analysis:editor.personName', { count: index + 1 })} ${t(`analysis:attributes.${field}`)}`} disabled={!canEdit} onChange={(event) => updatePerson(index, field, event.target.value)} rows={2} value={person[field]} /></label>)}</TabsContent>)}</Tabs>}{canEdit && <div className="flex items-center gap-2"><Button onClick={() => { setTpTab(tp.involved_characters.length); onTurningPointChange({ ...tp, involved_characters: [...tp.involved_characters, { name: '', goal: '', conflict: '', choice: '', action: '', change: '' }] }) }} size="sm" variant="outline"><Plus />{t('analysis:editor.addPerson')}</Button>{tp.involved_characters.length > 0 && <Button aria-label={t('analysis:editor.removePerson', { count: activePersonIndex + 1 })} onClick={() => removePerson(activePersonIndex)} size="sm" variant="outline"><Trash2 />{t('common:actions.delete')}</Button>}</div>}</div>}{editor === 'character' && character && <div className="space-y-3"><label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.name')}<Input aria-label={t('analysis:editor.characterName')} disabled={!canEdit} onChange={(event) => updateCharacter('name', event.target.value)} value={character.name} /></label>{characterNameError && <p className="text-sm text-destructive" role="alert">{t('analysis:characterManagement.invalidName')}</p>}<label className="grid gap-1 text-sm font-medium">{t('analysis:attributes.voiceTraits')}<Textarea aria-label={`${character.name} ${t('analysis:attributes.voiceTraits')}`} disabled={!canEdit} onChange={(event) => updateCharacter('voice_traits', event.target.value)} rows={2} value={character.voice_traits ?? ''} /></label><VoiceControls canEdit={canEdit} documentId={documentId} isDraft={isDraft} onGenerate={voiceDraft.generate} onAssign={voiceDraft.assign} busy={voiceDraft.busy} generating={voiceDraft.generating} onVoiceDeleted={handleDeletedVoice} onVoicesChange={onVoicesChange} sourceFountain={sourceFountain} speaker={character.name} voiceAssignments={voiceDraft.assignments} voiceState={voiceStates[voiceLibraryKey(voiceIdForSpeaker(voiceDraft.assignments, character.name) ?? '')]} voiceTraits={character.voice_traits ?? ''} />{([['external_goal', 'externalGoal'], ['internal_need', 'internalNeed'], ['fear_or_cost', 'fearCost'], ['obstacle', 'obstacle'], ['choice', 'choice'], ['agency', 'agency'], ['goal_to_outcome', 'goalOutcome']] as const).map(([field, label]) => <CharacterFieldCollapsible defaultOpen={false} fieldLabel={t(`analysis:attributes.${label}`)} key={field}><Textarea aria-label={`${character.name} ${t(`analysis:attributes.${label}`)}`} disabled={!canEdit} onChange={(event) => updateCharacter(field, event.target.value)} rows={2} value={character[field] ?? ''} /></CharacterFieldCollapsible>)}<div className="text-sm font-medium">{t('analysis:attributes.relatedTurningPoints')}<div className="mt-1 flex gap-3">{[1, 2, 3, 4, 5].map((tpNumber) => <label className="flex items-center gap-1 text-xs font-normal" key={tpNumber}><input aria-label={`${character.name} TP${tpNumber}`} checked={(character.related_turning_points ?? []).includes(tpNumber)} className="size-4" disabled={!canEdit} onChange={() => toggleTurningPoint(tpNumber)} type="checkbox" />TP{tpNumber}</label>)}</div></div></div>}<DialogFooter><Button disabled={voiceDraft.cancelling} onClick={() => closeEditor(false)} variant="outline">{canEdit ? t('common:actions.cancel') : t('common:actions.ok')}</Button>{canEdit && <Button disabled={voiceDraft.busy || pendingUnavailable} onClick={saveEditor}>{t('common:actions.ok')}</Button>}</DialogFooter></DialogContent></Dialog>
}

// Per-speaker voice controls shown below the Voice traits field: an editable,
// ephemeral check-text field, a Play button (enabled only when a voice exists),
// and a Generate button. Rendered for both characters and the narrator.
function VoiceControls({ canEdit, documentId, isDraft, onGenerate, onAssign, busy, generating, onVoiceDeleted, onVoicesChange, sourceFountain, speaker, voiceAssignments, voiceState, voiceTraits }: {
  canEdit: boolean
  documentId: string
  isDraft: boolean
  onGenerate: (speaker: string, traits: string) => Promise<boolean>
  onAssign: (voice: VoiceSummary, speaker: string, traits: string) => Promise<boolean>
  busy: boolean
  generating: boolean
  onVoiceDeleted: (voice: VoiceSummary) => void
  onVoicesChange: (voices: VoiceSummary[]) => void
  sourceFountain: string
  speaker: string
  voiceAssignments: VoiceAssignment[]
  voiceState?: VoiceSummary
  voiceTraits: string
}) {
  const { t } = useTranslation(['analysis', 'common'])
  const [libraryOpen, setLibraryOpen] = useState(false)
  const [checkText, setCheckText] = useState(() => firstUtteranceLine(sourceFountain, speaker, narratorSpeakerName(sourceFountain)))
  const voiceId = voiceIdForSpeaker(voiceAssignments, speaker)

  const { voicesById, isDeleted } = useVoiceLibrary()
  const preview = useVoicePreview({ documentId, isDraft, text: checkText, disabled: busy, voicesById, isDeleted })
  const playing = Boolean(preview.activeVoiceId || preview.loadingVoiceId)
  const previewError = preview.error ? localizeUiError(t as unknown as TFunction<'errors'>, toUiError(preview.error, 'HTTP_ERROR')).message : undefined
  const changeLibraryOpen = (open: boolean) => { if (!open) preview.stop(); setLibraryOpen(open) }
  const play = () => {
    if (!voiceId) return
    const voice = voiceState ?? { ...unavailableVoiceSummary(voiceId), availability: 'available' as const, expiry_state: 'unknown' as const }
    return preview.play(voice)
  }

  return <div className="space-y-2 rounded-md border bg-muted/30 p-2">
    <AssignedVoiceLabel voiceId={voiceId} />
    <label className="grid gap-1 text-xs font-medium text-muted-foreground">{t('analysis:voices.checkText')}
      <Textarea aria-label={`${speaker} ${t('analysis:voices.checkText')}`} className="min-h-16 bg-background text-sm leading-6 text-foreground" onChange={(event) => setCheckText(event.target.value)} rows={2} value={checkText} />
    </label>
    {previewError && <p role="alert" className="text-xs text-destructive">{previewError}</p>}
    {generating && <p aria-live="polite" className="text-xs text-muted-foreground" role="status">{t('analysis:voices.generatingSpeaker', { speaker })}</p>}
    {voiceState && !voiceCanBeUsed(voiceState) && <p className="text-xs text-destructive" role="status">{t('analysis:voices.voiceCannotBeAssigned')}</p>}
    <div className="flex flex-wrap items-center gap-2">
      {canEdit && <><Button aria-label={`${speaker} ${t('analysis:voices.generate')}`} disabled={busy || playing || !voiceTraits.trim()} onClick={() => { void onGenerate(speaker, voiceTraits) }} size="sm" variant="default">{busy ? <LoaderCircle className="animate-spin" /> : <Sparkles />}{generating ? t('analysis:voices.generating') : t('analysis:voices.generate')}</Button><Button disabled={busy || playing} onClick={() => setLibraryOpen(true)} size="sm" variant="outline"><Library />{t('analysis:voices.useVoice')}</Button></>}
      <Button aria-label={`${speaker} ${t('analysis:voices.play')}`} disabled={busy || !voiceId || !checkText.trim() || playing || Boolean(voiceState && !voiceCanBeUsed(voiceState))} onClick={() => { void play() }} size="sm" variant="outline"><Play />{t('analysis:voices.play')}</Button>
    </div>
    <VoiceLibraryDialog assignedVoiceIds={voiceAssignments.map((assignment) => assignment.voice_id).filter((id): id is string => typeof id === 'string')} preview={{ ...preview, error: previewError }} onOpenChange={changeLibraryOpen} onSelect={(voice) => { preview.stop(); return onAssign(voice, speaker, voiceTraits) }} onVoiceDeleted={onVoiceDeleted} onVoicesChange={onVoicesChange} open={libraryOpen} selectedVoiceId={voiceId} />
  </div>
}

function voiceCanBeUsed(voice: VoiceSummary): boolean {
  return voice.availability === 'available' && voice.expiry_state !== 'expired' && voice.expiry_state !== 'stale'
}

function VoiceBatchResultDialog({ result, onClose, onManage }: { result?: VoiceBatchResult; onClose: () => void; onManage: () => void }) {
  const { t } = useTranslation(['analysis', 'common'])
  return <Dialog open={Boolean(result)} onOpenChange={(open) => { if (!open) onClose() }}>
    <DialogContent aria-describedby={undefined}>
      <DialogHeader><DialogTitle>{t('analysis:voices.batchResultTitle')}</DialogTitle></DialogHeader>
      <div className="max-h-[60vh] space-y-4 overflow-y-auto">
        <section aria-label={t('analysis:voices.batchGenerated', { count: result?.generated.length ?? 0 })}>
          <h3 className="font-medium">{t('analysis:voices.batchGenerated', { count: result?.generated.length ?? 0 })}</h3>
          {result?.generated.length ? <ul className="list-inside list-disc">{result.generated.map((speaker) => <li key={speaker}>{speaker}</li>)}</ul> : <p>{t('analysis:voices.batchNone')}</p>}
        </section>
        <section aria-label={t('analysis:voices.batchFailed', { count: result?.failed.length ?? 0 })}>
          <h3 className="font-medium">{t('analysis:voices.batchFailed', { count: result?.failed.length ?? 0 })}</h3>
          {result?.failed.length ? <ul className="space-y-3">{result.failed.map((failure) => <li key={failure.speaker}>
            <p className="font-medium">{failure.speaker}</p>
            <p className="text-sm">{t(`analysis:voices.failureReasons.${failure.reason}`)}</p>
            <p className="text-sm text-muted-foreground">{t(`analysis:voices.failureActions.${failure.reason}`)}</p>
          </li>)}</ul> : <p>{t('analysis:voices.batchNone')}</p>}
        </section>
      </div>
      <DialogFooter>
        {Boolean(result?.failed.length) && <Button variant="outline" onClick={onManage}>{t('analysis:voices.openLibrary')}</Button>}
        <Button onClick={onClose}>{t('common:actions.close')}</Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
}

function VoiceLimitDialog({ onManage, onOpenChange, open }: { onManage: () => void; onOpenChange: (open: boolean) => void; open: boolean }) {
  const { t } = useTranslation(['analysis', 'common'])
  return <AlertDialog onOpenChange={onOpenChange} open={open}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:sections.characters')}</AlertDialogTitle><AlertDialogDescription>{t('analysis:voices.limitExceeded')}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><Button onClick={() => { onOpenChange(false); onManage() }} variant="outline">{t('analysis:voices.openLibrary')}</Button><AlertDialogAction onClick={() => onOpenChange(false)}>{t('common:actions.close')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
}

function VoiceCreationFailureDialog({ failure, onOpenChange }: { failure?: VoiceCreationFailure; onOpenChange: (open: boolean) => void }) {
  const { t } = useTranslation(['analysis', 'common'])
  const reason = failure?.reason ?? 'unknown'
  return <AlertDialog onOpenChange={onOpenChange} open={Boolean(failure)}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t('analysis:voices.creationFailedTitle')}</AlertDialogTitle><AlertDialogDescription asChild><div className="space-y-2"><p>{failure?.speaker}</p><p>{t(`analysis:voices.failureReasons.${reason}`)}</p><p>{t(`analysis:voices.failureActions.${reason}`)}</p></div></AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogAction onClick={() => onOpenChange(false)}>{t('common:actions.close')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
}

function CharacterFieldCollapsible({ children, defaultOpen = true, fieldLabel }: { children: ReactNode; defaultOpen?: boolean; fieldLabel: string }) {
  const [open, setOpen] = useState(defaultOpen)
  return <Collapsible className="rounded-md border bg-background" onOpenChange={setOpen} open={open}><CollapsibleTrigger asChild><button className="flex w-full items-center justify-between px-3 py-2 text-left text-sm font-medium hover:bg-accent/40" type="button">{fieldLabel}<ChevronDown className={`size-4 text-muted-foreground transition-transform ${open ? '' : '-rotate-90'}`} /></button></CollapsibleTrigger><CollapsibleContent><div className="border-t p-2">{children}</div></CollapsibleContent></Collapsible>
}
