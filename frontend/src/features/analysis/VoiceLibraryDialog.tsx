import { AlertTriangle, BookOpen, ChevronDown, LoaderCircle, Play, RefreshCw, Trash2, UserRound } from 'lucide-react'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { TFunction } from 'i18next'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { getVoice, getVoiceUsages, type VoiceSummary, type VoiceUsageList } from '@/api/voices'
import { localizeUiError, toUiError } from '@/i18n/errors'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { useVoiceLibrary } from './VoiceLibraryProvider'
import { voiceLibraryKey } from './voice-assignments'

export interface VoiceCandidatePreview {
  text: string
  activeVoiceId?: string
  loadingVoiceId?: string
  disabled: boolean
  error?: string
  play(voice: VoiceSummary): Promise<void>
  stop(): void
}

export interface VoiceLibraryDialogProps {
  preview?: VoiceCandidatePreview
  open: boolean
  onCloseAutoFocus?: (event: Event) => void
  onOpenChange: (open: boolean) => void
  onSelect?: (voice: VoiceSummary) => boolean | void | Promise<boolean | void>
  onVoicesChange?: (voices: VoiceSummary[]) => void
  onVoiceDeleted?: (voice: VoiceSummary) => void
  selectedVoiceId?: string
  assignedVoiceIds?: string[]
}

function errorMessage(error: unknown, t: TFunction<'errors'>): string {
  return localizeUiError(t, toUiError(error, 'HTTP_ERROR')).message
}

const voiceDateFormatter = new Intl.DateTimeFormat('ja-JP', {
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
})

function formatVoiceDateTime(value: string): string | null {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const parts = Object.fromEntries(voiceDateFormatter.formatToParts(date).map(({ type, value: partValue }) => [type, partValue]))
  const { year, month, day, hour, minute, second } = parts
  if (!year || !month || !day || !hour || !minute || !second) return null
  return `${year}/${month}/${day} ${hour}:${minute}:${second}`
}

function isUsable(voice: VoiceSummary): boolean {
  return voice.availability === 'available'
    && voice.expiry_state !== 'expired'
    && voice.expiry_state !== 'stale'
}

export function VoiceLibraryDialog({ preview, onCloseAutoFocus, open, onOpenChange, onSelect, onVoicesChange, onVoiceDeleted, selectedVoiceId, assignedVoiceIds = [] }: VoiceLibraryDialogProps) {
  const { t } = useTranslation(['analysis', 'common', 'errors'])
  const { t: tErrors } = useTranslation('errors')
  const library = useVoiceLibrary()
  const libraryRef = useRef(library)
  useEffect(() => { libraryRef.current = library }, [library])
  const [voices, setVoices] = useState<VoiceSummary[]>([])
  const [usagesByVoice, setUsagesByVoice] = useState<Record<string, VoiceUsageList>>({})
  const [loading, setLoading] = useState(false)
  const [busyVoiceId, setBusyVoiceId] = useState<string>()
  const [error, setError] = useState('')
  const [checkedIds, setCheckedIds] = useState<Set<string>>(new Set())
  const selectionCountId = useId()
  const [deleteTargets, setDeleteTargets] = useState<{ voice: VoiceSummary; usages: VoiceUsageList }[]>([])
  const { deletion } = library
  const deleting = deletion.running
  const visibleVoices = voices
    .filter(voice => voice.availability === 'available')
    .map(voice => library.voicesById[voiceLibraryKey(voice.voice_id)] ?? voice)
    .filter(voice => voice.availability === 'available' && !library.isDeleted(voice.voice_id))
  const selected = visibleVoices.filter(voice => checkedIds.has(voice.voice_id))
  const canDelete = (voice: VoiceSummary) => !deletion.needsCheck && voice.availability === 'available'
    && !library.isDeleted(voice.voice_id)
    && !deletion.entries.some(row => row.voice.voice_id === voice.voice_id && ['uncertain', 'absent', 'deleted'].includes(row.outcome))
  const refreshGeneration = useRef(0)
  const translationRef = useRef(t)
  const errorTranslationRef = useRef(tErrors)
  const voicesChangeRef = useRef(onVoicesChange)

  useEffect(() => {
    translationRef.current = t
    errorTranslationRef.current = tErrors
    voicesChangeRef.current = onVoicesChange
  }, [onVoicesChange, t, tErrors])

  const refresh = useCallback(async () => {
    const generation = ++refreshGeneration.current
    const token = libraryRef.current.deletion.snapshotToken()
    setLoading(true)
    setUsagesByVoice({})
    setDeleteTargets([])
    setError('')
    try {
      const result = await libraryRef.current.refresh()
      if (generation !== refreshGeneration.current) return
      if (result.complete) libraryRef.current.deletion.reconcile(result.voices, token)
      const fresh = result.voices.filter(v => !libraryRef.current.isDeleted(v.voice_id))
      setVoices(fresh)
      setCheckedIds((current) => new Set([...current].filter((id) => fresh.some((voice) => voice.voice_id === id && voice.availability === 'available'))))
      voicesChangeRef.current?.(fresh)
      if (!result.complete) setError(translationRef.current('analysis:voices.libraryIncomplete'))
    } catch (cause) {
      if (generation !== refreshGeneration.current) return
      setVoices([])
      setCheckedIds(new Set())
      setDeleteTargets([])
      setUsagesByVoice({})
      setError(errorMessage(cause, errorTranslationRef.current))
    } finally {
      if (generation === refreshGeneration.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    // Opening the dialog starts a network refresh; its loading state belongs to that request.
    // oxlint-disable-next-line react/set-state-in-effect
    if (open) void refresh()
    return () => { refreshGeneration.current++ }
  }, [open, refresh, library.session])

  const updateVoice = (updated: VoiceSummary) => {
    refreshGeneration.current += 1
    setLoading(false)
    const next = voices.map((voice) => voice.voice_id === updated.voice_id ? updated : voice)
    setVoices(next)
    onVoicesChange?.(next)
  }

  const selectVoice = async (voice: VoiceSummary) => {
    if (!onSelect || busyVoiceId) return
    preview?.stop()
    setBusyVoiceId(voice.voice_id)
    setError('')
    try {
      const current = await getVoice(voice.voice_id)
      if (!library.isCurrentSession()) return
      updateVoice(current)
      const shared = libraryRef.current.voicesById[voiceLibraryKey(current.voice_id)]
      if (!isUsable(current) || libraryRef.current.deletion.isBlocked(current.voice_id) || libraryRef.current.isDeleted(current.voice_id) || (shared && !isUsable(shared))) {
        setError(t('analysis:voices.voiceCannotBeAssigned'))
        return
      }
      if (await onSelect(current) === false) {
        setError(t('analysis:voices.temporaryDeleteFailed'))
        return
      }
      onOpenChange(false)
    } catch (cause) {
      setError(errorMessage(cause, tErrors))
    } finally {
      setBusyVoiceId(undefined)
    }
  }

  const toggleUsages = async (voice: VoiceSummary) => {
    if (busyVoiceId) return
    if (usagesByVoice[voice.voice_id]) {
      setUsagesByVoice((current) => {
        const next = { ...current }
        delete next[voice.voice_id]
        return next
      })
      return
    }
    setBusyVoiceId(voice.voice_id)
    setError('')
    try {
      const usages = await getVoiceUsages(voice.voice_id)
      setUsagesByVoice((current) => ({ ...current, [voice.voice_id]: usages }))
    } catch (cause) {
      setError(errorMessage(cause, tErrors))
    } finally {
      setBusyVoiceId(undefined)
    }
  }

  const prepareDelete = async () => {
    if (loading || busyVoiceId || deleting || deletion.needsCheck) return
    const targets = selected.filter(canDelete)
    if (!targets.length) return
    setBusyVoiceId(targets[0].voice_id)
    setError('')
    try {
      const checked = []
      // Check every target before opening a single confirmation.
      for (const voice of targets) {
        const usages = await getVoiceUsages(voice.voice_id)
        if (!library.isCurrentSession()) return
        setUsagesByVoice((current) => ({ ...current, [voice.voice_id]: usages }))
        if (!usages.complete) {
          setError(t('analysis:voices.libraryIncomplete'))
          return
        }
        checked.push({ voice, usages })
      }
      setDeleteTargets(checked)
    } catch (cause) {
      setError(errorMessage(cause, tErrors))
    } finally {
      setBusyVoiceId(undefined)
    }
  }

  const confirmDelete = async () => {
    if (!library.isCurrentSession() || !deleteTargets.length || deleting || deleteTargets.some(({ voice, usages }) => !usages.complete || !canDelete(voice))) return
    const batch = deleteTargets.map(({ voice }) => voice)
    setDeleteTargets([])
    let remaining = voices
    const result = await deletion.start(batch, voice => {
      refreshGeneration.current += 1
      setLoading(false)
      remaining = remaining.filter(item => item.voice_id !== voice.voice_id)
      setVoices(current => current.filter(item => item.voice_id !== voice.voice_id))
      onVoicesChange?.(remaining)
      onVoiceDeleted?.(voice)
      setCheckedIds(current => {
        const next = new Set(current)
        next.delete(voice.voice_id)
        return next
      })
      setUsagesByVoice(current => {
        const next = { ...current }
        delete next[voice.voice_id]
        return next
      })
    })
    if (!result) return
    if ('cause' in result) {
      const message = t('analysis:voices.bulkDeleteFailed', { count: result.count, message: errorMessage(result.cause, tErrors) })
      setError(message)
      toast.error(message)
    } else if (result.count > 0) {
      toast.success(t('analysis:voices.voicesDeleted', { count: result.count }))
    }
  }

  const blocked = loading || Boolean(busyVoiceId) || deleting
  const changeOpen = (nextOpen: boolean) => {
    if (busyVoiceId) return
    if (!nextOpen) {
      preview?.stop()
      refreshGeneration.current += 1
      setCheckedIds(new Set())
      setDeleteTargets([])
    }
    onOpenChange(nextOpen)
  }
  const deletable = visibleVoices.filter(canDelete)
  const allChecked = deletable.length > 0 && deletable.every(voice => checkedIds.has(voice.voice_id))
  const toggleChecked = (voiceId: string) => {
    setCheckedIds((current) => {
      const next = new Set(current)
      if (next.has(voiceId)) next.delete(voiceId)
      else next.add(voiceId)
      return next
    })
  }

  const assignedVoiceIdSet = new Set(assignedVoiceIds.map(voiceLibraryKey))
  const sortedVoices = visibleVoices.sort((left, right) => {
    const leftAssigned = assignedVoiceIdSet.has(voiceLibraryKey(left.voice_id))
    const rightAssigned = assignedVoiceIdSet.has(voiceLibraryKey(right.voice_id))
    if (leftAssigned !== rightAssigned) return leftAssigned ? -1 : 1

    const leftCreatedAt = left.created_at ? Date.parse(left.created_at) : Number.NaN
    const rightCreatedAt = right.created_at ? Date.parse(right.created_at) : Number.NaN
    const leftHasCreatedAt = Number.isFinite(leftCreatedAt)
    const rightHasCreatedAt = Number.isFinite(rightCreatedAt)
    if (leftHasCreatedAt !== rightHasCreatedAt) return leftHasCreatedAt ? -1 : 1
    if (leftHasCreatedAt && rightHasCreatedAt && leftCreatedAt !== rightCreatedAt) return rightCreatedAt - leftCreatedAt

    if (!leftHasCreatedAt && !rightHasCreatedAt) {
      const leftExpiresAt = left.expire_time ? Date.parse(left.expire_time) : Number.NaN
      const rightExpiresAt = right.expire_time ? Date.parse(right.expire_time) : Number.NaN
      const leftHasExpiry = Number.isFinite(leftExpiresAt)
      const rightHasExpiry = Number.isFinite(rightExpiresAt)
      if (leftHasExpiry !== rightHasExpiry) return leftHasExpiry ? -1 : 1
      if (leftHasExpiry && rightHasExpiry && leftExpiresAt !== rightExpiresAt) return rightExpiresAt - leftExpiresAt
    }
    return 0
  })

  return <>
    <Dialog onOpenChange={changeOpen} open={open}>
      <DialogContent aria-describedby={undefined} onCloseAutoFocus={onCloseAutoFocus} className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t('analysis:voices.libraryTitle')}</DialogTitle>
        </DialogHeader>
        {!onSelect && <p className="text-xs text-muted-foreground">{t('analysis:voices.providerNameHint')}</p>}
        {deletion.entries.length > 0 && <section className="space-y-2 rounded-md border bg-muted/30 p-3 text-sm" aria-live="polite">
          <div className="flex items-center justify-between gap-2">
            <strong>{t('analysis:voices.deleteProgress', {
              done: deletion.entries.filter(row => !['pending', 'deleting'].includes(row.outcome)).length,
              total: deletion.entries.length,
            })}</strong>
            {!deleting && !deletion.needsCheck && <Button size="sm" variant="ghost" onClick={deletion.dismiss}>
              {t('analysis:voices.dismissResults')}
            </Button>}
            {deleting && <Button size="sm" variant="outline" disabled={deletion.stopping} onClick={deletion.stop}>
              {t(deletion.stopping ? 'analysis:voices.stoppingDelete' : 'analysis:voices.stopDelete')}
            </Button>}
          </div>
          <ul className="max-h-32 overflow-auto">{deletion.entries.map(({ voice, outcome }) =>
            <li key={voice.voice_id} className="flex justify-between gap-3">
              <span className="break-all">{voice.display_name || voice.voice_id}</span>
              <span className="shrink-0">{t(`analysis:voices.deletion.${outcome}`)}</span>
            </li>)}</ul>
        </section>}
        {preview?.error && <p role="alert" className="text-sm text-destructive">{preview.error}</p>}
        {error && <p className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-sm text-destructive" role="alert">{error}</p>}
        {loading && visibleVoices.length === 0 && <p className="flex items-center gap-2 text-sm text-muted-foreground" role="status"><LoaderCircle className="size-4 animate-spin" />{t('analysis:voices.libraryLoading')}</p>}
        {!loading && visibleVoices.length === 0 && !error && <p className="text-sm text-muted-foreground">{t('analysis:voices.libraryEmpty')}</p>}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-sm">
            <label className="flex items-center gap-2">
              <input aria-checked={allChecked ? true : selected.length > 0 ? 'mixed' : false} aria-describedby={selectionCountId} checked={allChecked} className="size-4" disabled={blocked || deletable.length === 0} onChange={() => setCheckedIds(allChecked ? new Set() : new Set(deletable.map((voice) => voice.voice_id)))} ref={(element) => { if (element) element.indeterminate = !allChecked && selected.length > 0 }} type="checkbox" />
              {t('analysis:voices.selectAll')}
            </label>
            <span className="tabular-nums text-muted-foreground" id={selectionCountId}>({selected.length}/{visibleVoices.length})</span>
          </div>
          <Button disabled={blocked || !deletable.some(v => checkedIds.has(v.voice_id))} onClick={() => { void prepareDelete() }} size="sm" variant="destructive">
            {busyVoiceId ? <LoaderCircle className="animate-spin" /> : <Trash2 />}{t('analysis:voices.deleteSelected', { count: selected.length })}
          </Button>
        </div>
        <div aria-label={t('analysis:voices.libraryTitle')} className="space-y-3" role="list">
          {sortedVoices.map((voice) => {
            const expandedUsages = usagesByVoice[voice.voice_id]
            const availabilityKey = voice.availability === 'available' ? 'available' : voice.availability
            const expiryKey = voice.expiry_state
            const createdAt = voice.created_at ? formatVoiceDateTime(voice.created_at) : null
            const expiresAt = voice.expire_time ? formatVoiceDateTime(voice.expire_time) : null
            return <article className="space-y-2 rounded-md border p-3" key={voice.voice_id} role="listitem">
              <div className="flex items-start gap-2">
                <input aria-label={t('analysis:voices.selectVoice', { voice: voice.display_name || voice.voice_id })} checked={checkedIds.has(voice.voice_id)} className="mt-1 size-4 shrink-0" disabled={blocked || !canDelete(voice)} onChange={() => toggleChecked(voice.voice_id)} type="checkbox" />
                <h3 className="min-w-0 font-medium [overflow-wrap:anywhere]">{voice.display_name || voice.voice_id}</h3>
              </div>
              <div className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-3">
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <p className="min-w-0 break-all font-mono text-xs text-muted-foreground">{voice.voice_id}</p>
                    {selectedVoiceId && voiceLibraryKey(selectedVoiceId) === voice.voice_id && <Badge variant="secondary">{t('analysis:voices.currentlyAssigned')}</Badge>}
                    <Badge variant={voice.availability === 'available' ? 'outline' : 'destructive'}>{t(`analysis:voices.availability.${availabilityKey}`)}</Badge>
                    <Badge variant={voice.expiry_state === 'expired' ? 'destructive' : 'outline'}>{t(`analysis:voices.expiry.${expiryKey}`)}</Badge>
                  </div>
                  {preview && (preview.loadingVoiceId === voice.voice_id || preview.activeVoiceId === voice.voice_id) && <p role="status">{t(preview.loadingVoiceId === voice.voice_id ? 'analysis:voices.previewLoading' : 'analysis:voices.previewPlaying')}</p>}
                  {voice.voice_traits && <p className="whitespace-pre-wrap text-sm text-muted-foreground">{voice.voice_traits}</p>}
                  <p className="text-xs text-muted-foreground">{createdAt && <>
                    <span>{t('analysis:voices.createdAt', { date: createdAt })}</span>
                    <span>{t('analysis:voices.dateSeparator')}</span>
                  </>}{expiresAt
                    ? t('analysis:voices.expiresAt', { date: expiresAt })
                    : t('analysis:voices.expiryUnknown')}</p>
                  <Button aria-controls={`voice-usages-${voice.voice_id}`} aria-expanded={Boolean(expandedUsages)} className="h-auto justify-start gap-1 p-0 text-xs text-muted-foreground" disabled={blocked} onClick={() => { void toggleUsages(voice) }} size="sm" variant="ghost">
                    {voice.usage_count === null
                      ? t('analysis:voices.usageCountUnknown')
                      : t('analysis:voices.usageCount', { count: voice.usage_count })}
                    {busyVoiceId === voice.voice_id ? <LoaderCircle className="size-3 animate-spin" /> : <ChevronDown className={`size-3 transition-transform ${expandedUsages ? 'rotate-180' : ''}`} />}
                  </Button>
                </div>
                <div className="flex shrink-0 items-start justify-end gap-1">
                  {onSelect && preview && <Button aria-label={t('analysis:voices.playCandidate', { voice: voice.display_name || voice.voice_id })} disabled={blocked || preview.disabled || !preview.text.trim() || !isUsable(voice) || preview.loadingVoiceId === voice.voice_id || preview.activeVoiceId === voice.voice_id} onClick={() => { void preview.play(voice) }} size="sm" variant="outline">{preview.loadingVoiceId === voice.voice_id ? <LoaderCircle className="animate-spin" /> : <Play />}{t('analysis:voices.play')}</Button>}
                  {onSelect && <Button disabled={blocked || deletion.isBlocked(voice.voice_id) || !isUsable(voice)} onClick={() => { void selectVoice(voice) }} size="sm" variant="default">
                    {busyVoiceId === voice.voice_id ? <LoaderCircle className="animate-spin" /> : null}{t('analysis:voices.useVoice')}
                  </Button>}
                </div>
              </div>
              <div className="rounded bg-muted/40 p-2 text-sm" hidden={!expandedUsages} id={`voice-usages-${voice.voice_id}`}>
                {expandedUsages && <>
                  {!expandedUsages.complete && <p className="mb-2 flex items-center gap-1 text-destructive"><AlertTriangle className="size-4" />{t('analysis:voices.libraryIncomplete')}</p>}
                  {expandedUsages.usages.length === 0
                    ? <p className="text-muted-foreground">{t('analysis:voices.noUsages')}</p>
                    : <ul className="space-y-1">{expandedUsages.usages.map((usage) => <li key={`${usage.document_id}-${usage.speaker}`}>{usage.title} ; {usage.speaker}</li>)}</ul>}
                </>}
              </div>
            </article>
          })}
        </div>
        <DialogFooter>
          <Button disabled={blocked || deleteTargets.length > 0} onClick={() => { void refresh() }} variant="outline">{loading ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}{t('analysis:voices.refreshLibrary')}</Button>
          <Button disabled={Boolean(busyVoiceId)} onClick={() => changeOpen(false)} variant="outline">{t('common:actions.close')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <AlertDialog onOpenChange={(nextOpen) => { if (!nextOpen && !deleting) setDeleteTargets([]) }} open={deleteTargets.length > 0}>
      <AlertDialogContent className="max-h-[85vh] grid-rows-[auto_minmax(0,1fr)_auto] data-[size=default]:sm:max-w-md">
        <AlertDialogHeader>
          <AlertDialogTitle>{t('analysis:voices.deleteSelectedTitle', { count: deleteTargets.length })}</AlertDialogTitle>
        </AlertDialogHeader>
        <AlertDialogDescription asChild>
          <dl className="min-w-0 divide-y overflow-y-auto pr-1 text-left [overflow-wrap:anywhere]" tabIndex={0}>
            {deleteTargets.map(({ voice, usages }) => <div className="space-y-1 py-2 first:pt-0 last:pb-0" key={voice.voice_id}>
              <dt className="text-base leading-5 font-semibold text-foreground">{voice.display_name || voice.voice_id}</dt>
              {usages.usages.length === 0
                ? <dd className="pl-4 text-xs">{t('analysis:voices.noUsages')}</dd>
                : usages.usages.map((usage) => <dd className="flex flex-wrap gap-x-4 gap-y-1 pl-4 text-sm" key={`${usage.document_id}-${usage.speaker}`}>
                  <span className="flex min-w-0 items-start gap-1.5">
                    <BookOpen aria-hidden className="mt-0.5 size-4 shrink-0" />
                    <span><span className="sr-only">{t('analysis:voices.usageDocument')} </span>{usage.title}</span>
                  </span>
                  <span className="flex min-w-0 items-start gap-1.5">
                    <UserRound aria-hidden className="mt-0.5 size-4 shrink-0" />
                    <span><span className="sr-only">{t('analysis:voices.usageSpeaker')} </span>{usage.speaker}</span>
                  </span>
                </dd>)}
            </div>)}
          </dl>
        </AlertDialogDescription>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={deleting}>{t('common:actions.cancel')}</AlertDialogCancel>
          <AlertDialogAction className="bg-destructive text-destructive-foreground hover:bg-destructive/90" disabled={deleting || !deleteTargets.length || deleteTargets.some(({ usages }) => !usages.complete)} onClick={(event) => { event.preventDefault(); void confirmDelete() }}>
            {deleting ? <LoaderCircle className="animate-spin" /> : <Trash2 />}{deleting ? t('analysis:voices.deletingVoice') : t('common:actions.delete')}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </>
}
