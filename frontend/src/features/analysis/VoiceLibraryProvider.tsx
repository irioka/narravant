import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { listVoiceRegistryLabels, listVoices, type VoiceList, type CreateVoiceResult, type VoiceSummary } from '@/api/voices'
import { voiceLibraryKey } from './voice-assignments'
import { VoiceLibraryDialog } from './VoiceLibraryDialog'
import { useVoiceDeletion } from './use-voice-deletion'

interface VoiceLibraryContextValue {
  deletion: ReturnType<typeof useVoiceDeletion>
  status: 'loading' | 'ready' | 'unknown'
  session: number
  isCurrentSession(): boolean
  refresh(): Promise<VoiceList>
  voicesById: Readonly<Record<string, VoiceSummary>>
  localDisplayNames: ReadonlyMap<string, string>
  openManagement(): void
  mergeVoices(voices: VoiceSummary[]): void
  markDeleted(voice: VoiceSummary): void
  isDeleted(voiceId: string): boolean
  rememberCreatedVoice(voice: CreateVoiceResult): void
}

const VoiceLibraryContext = createContext<VoiceLibraryContextValue | undefined>(undefined)

export function VoiceLibraryProvider({ children, loadOnMount = true }: { children: ReactNode; loadOnMount?: boolean }) {
  const epoch = useRef(0)
  const [session, setSession] = useState(0)
  const isCurrentSession = useCallback(() => epoch.current === session, [session])
  const sequence = useRef(0)
  const created = useRef(new Set<string>())
  const [status, setStatus] = useState<VoiceLibraryContextValue['status']>('loading')
  const [voicesById, setVoicesById] = useState<Record<string, VoiceSummary>>({})
  const [localDisplayNames, setLocalDisplayNames] = useState<ReadonlyMap<string, string>>(() => new Map())
  useEffect(() => {
    if (!window.narravantDesktop) return
    const controller = new AbortController()
    void listVoiceRegistryLabels(controller.signal).then((labels) => {
      if (controller.signal.aborted || epoch.current !== 0) return
      const names = new Map<string, string>()
      for (const { voice_id, display_name } of labels) {
        if (display_name) names.set(voice_id, display_name)
      }
      setLocalDisplayNames(names)
    }).catch(() => {
      // An unavailable registry leaves assignment IDs visible.
    })
    return () => controller.abort()
  }, [])
  const deletedIds = useRef(new Set<string>())
  const [open, setOpen] = useState(false)
  const returnFocus = useRef<HTMLElement | null>(null)
  const openManagement = useCallback(() => {
    returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setOpen(true)
  }, [])
  const mergeVoices = useCallback((voices: VoiceSummary[]) => {
    if (session !== epoch.current) return
    setVoicesById((current) => {
      const next = { ...current }
      for (const voice of voices) {
        const key = voiceLibraryKey(voice.voice_id)
        if (deletedIds.current.has(key)) continue
        const previous = current[key]
        if (previous && !hasNewerVoiceCheck(voice, previous)) continue
        next[key] = { ...voice, voice_id: key }
      }
      return next
    })
  }, [session])
  const markDeleted = useCallback((voice: VoiceSummary) => {
    if (session !== epoch.current) return
    const key = voiceLibraryKey(voice.voice_id)
    deletedIds.current.add(key)
    setVoicesById((current) => ({ ...current, [key]: { ...voice, voice_id: key, availability: 'missing', expiry_state: 'unknown' } }))
  }, [session])
  const rememberCreatedVoice = useCallback((voice: CreateVoiceResult) => {
    if (session !== epoch.current) return
    created.current.add(voiceLibraryKey(voice.voice_id))
    mergeVoices([{
      voice_id: voice.voice_id, display_name: voice.display_name ?? null, speaker_label: voice.speaker,
      voice_traits: voice.voice_traits, language_code: null, created_at: null, created_at_source: 'unknown',
      expire_time: null, availability: 'available', expiry_state: 'unknown', last_checked_at: null, usage_count: null,
    }])
  }, [mergeVoices, session])
  const isDeleted = useCallback((voiceId: string) => deletedIds.current.has(voiceLibraryKey(voiceId)), [])
  const deletion = useVoiceDeletion(isDeleted, markDeleted)
  const refresh = useCallback(async (includeUsage = true) => {
    const request = ++sequence.current
    created.current.clear()
    try {
      const result = await listVoices(undefined, includeUsage)
      if (request !== sequence.current) throw new Error('Voice list superseded')
      const fresh: Record<string, VoiceSummary> = {}
      for (const voice of result.voices) {
        const key = voiceLibraryKey(voice.voice_id)
        if (!deletedIds.current.has(key)) fresh[key] = voice
      }
      const keep = new Set([...created.current, ...deletedIds.current])
      setVoicesById(current => {
        const next = { ...fresh }
        for (const key of keep) if (current[key]) next[key] = current[key]
        return next
      })
      setStatus(result.complete ? 'ready' : 'unknown')
      return result
    } catch (error) {
      if (request === sequence.current) setStatus('unknown')
      throw error
    }
  }, [])
  const resetDeletion = deletion.reset
  useEffect(() => {
    let active = true
    const invalidate = () => { sequence.current++ }
    const load = () => { void refresh(false).catch(() => { /* Explicit refresh shows the error. */ }) }
    // Avoid a duplicate request during the development-only StrictMode remount.
    if (loadOnMount) queueMicrotask(() => { if (active) load() })
    const unsubscribe = window.narravantDesktop?.onMenuAction?.(action => {
      if (action !== 'voiceKeySet' && action !== 'voiceKeyCleared') return
      invalidate()
      setSession(++epoch.current)
      setOpen(false)
      resetDeletion()
      deletedIds.current.clear()
      created.current.clear()
      setVoicesById({})
      setLocalDisplayNames(new Map())
      setStatus(action === 'voiceKeyCleared' ? 'unknown' : 'loading')
      if (action === 'voiceKeySet') load()
    })
    return () => {
      active = false
      invalidate()
      unsubscribe?.()
    }
  }, [loadOnMount, refresh, resetDeletion])
  const value = useMemo(() => ({ status, session, isCurrentSession, refresh, deletion, voicesById, localDisplayNames, openManagement, mergeVoices, markDeleted, isDeleted, rememberCreatedVoice }), [status, session, isCurrentSession, refresh, deletion, voicesById, localDisplayNames, openManagement, mergeVoices, markDeleted, isDeleted, rememberCreatedVoice])
  return <VoiceLibraryContext.Provider value={value}>{children}<VoiceLibraryDialog key={session} onCloseAutoFocus={(event) => { event.preventDefault(); returnFocus.current?.focus() }} open={open} onOpenChange={setOpen} onVoicesChange={mergeVoices} onVoiceDeleted={markDeleted} /></VoiceLibraryContext.Provider>
}

// oxlint-disable-next-line react/only-export-components
export function useVoiceLibrary(): VoiceLibraryContextValue {
  const value = useContext(VoiceLibraryContext)
  if (!value) throw new Error('VoiceLibraryProvider is required')
  return value
}

function hasNewerVoiceCheck(candidate: VoiceSummary, current: VoiceSummary): boolean {
  if (!candidate.last_checked_at) return false
  const candidateCheckedAt = Date.parse(candidate.last_checked_at)
  if (!Number.isFinite(candidateCheckedAt)) return false
  if (!current.last_checked_at) return true
  const currentCheckedAt = Date.parse(current.last_checked_at)
  return !Number.isFinite(currentCheckedAt) || candidateCheckedAt > currentCheckedAt
}
