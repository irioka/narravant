import { useCallback, useMemo, useRef, useState } from 'react'
import { ApiClientError } from '@/api/client'
import { deleteVoice, listVoices, type VoiceSummary } from '@/api/voices'
import { voiceLibraryKey } from './voice-assignments'

type Outcome = 'pending' | 'deleting' | 'deleted' | 'failed' | 'uncertain' | 'absent' | 'present'
type Entry = { voice: VoiceSummary; outcome: Outcome }
type Notify = (voice: VoiceSummary) => void

export function useVoiceDeletion(isDeleted: (id: string) => boolean, markDeleted: Notify) {
  const [entries, setEntries] = useState<Entry[]>([])
  const [running, setRunning] = useState(false)
  const [stopping, setStopping] = useState(false)
  const active = useRef(false)
  const cancelled = useRef(false)
  const generation = useRef(0)
  const unresolved = useRef<VoiceSummary | undefined>(undefined)
  const temporary = useRef(new Set<string>())
  const reserved = useRef(new Set<string>())
  const snapshotToken = useCallback(() => active.current ? undefined : generation.current, [])
  const needsCheck = entries.some(entry => entry.outcome === 'uncertain')
  const isBlocked = useCallback((id: string) => entries.some(entry =>
    voiceLibraryKey(entry.voice.voice_id) === voiceLibraryKey(id)
    && (entry.outcome === 'uncertain' || (running && ['pending', 'deleting'].includes(entry.outcome)))
  ), [entries, running])
  const removeTemporary = useCallback(async (id: string) => {
    const key = voiceLibraryKey(id)
    if (isDeleted(key)) return
    if (reserved.current.has(key) || temporary.current.has(key)
      || (unresolved.current && voiceLibraryKey(unresolved.current.voice_id) === key)) {
      throw new Error('Deletion already pending')
    }
    temporary.current.add(key)
    try {
      await deleteVoice(id)
    } finally {
      temporary.current.delete(key)
    }
  }, [isDeleted])
  const reset = useCallback(() => {
    generation.current++
    cancelled.current = true
    unresolved.current = undefined
    setEntries([])
    setStopping(false)
  }, [])
  const dismiss = useCallback(() => {
    if (!active.current && !unresolved.current) setEntries([])
  }, [])
  const stop = useCallback(() => {
    cancelled.current = true
    setStopping(true)
  }, [])

  const reconcile = useCallback((voices: VoiceSummary[], token: number | undefined) => {
    const voice = unresolved.current
    if (!voice || generation.current !== token) return
    const found = voices.find(item => voiceLibraryKey(item.voice_id) === voiceLibraryKey(voice.voice_id))
    if (found?.availability === 'unknown') return
    unresolved.current = undefined
    const outcome = found?.availability === 'available' ? 'present' : 'absent'
    setEntries(current => current.map(row => row.voice === voice ? { voice, outcome } : row))
    if (outcome === 'absent') {
      markDeleted(voice)
      return voice
    }
  }, [markDeleted])

  const start = useCallback(async (targets: VoiceSummary[], notify: Notify) => {
    if (active.current || unresolved.current || !targets.length
      || targets.some(v => isDeleted(v.voice_id) || temporary.current.has(voiceLibraryKey(v.voice_id)))) return
    const token = ++generation.current
    reserved.current = new Set(targets.map(v => voiceLibraryKey(v.voice_id)))
    active.current = true
    cancelled.current = false
    setStopping(false)
    setRunning(true)
    const batch = [...new Map(targets.map(v => [voiceLibraryKey(v.voice_id), v])).values()]
    setEntries(batch.map(voice => ({ voice, outcome: 'pending' })))
    const update = (voice: VoiceSummary, outcome: Outcome) =>
      setEntries(current => current.map(row => row.voice === voice ? { voice, outcome } : row))
    let count = 0
    try {
      for (const voice of batch) {
        if (cancelled.current || isDeleted(voice.voice_id)) break
        update(voice, 'deleting')
        try {
          await deleteVoice(voice.voice_id)
        } catch (cause) {
          if (generation.current !== token) return
          if (cause instanceof ApiClientError && (cause.status >= 400 && cause.status < 500
            || ['VOICE_PROVIDER_PERMISSION_DENIED', 'VOICE_USAGE_UNAVAILABLE', 'GEMINI_KEY_INVALID'].includes(cause.code))) {
            update(voice, 'failed')
          } else {
            // Never replay DELETE. A complete list includes the local assignment scan.
            unresolved.current = voice
            update(voice, 'uncertain')
            try {
              const snapshot = await listVoices()
              if (snapshot.complete && reconcile(snapshot.voices, token)) notify(voice)
            } catch {
              // The next explicit library refresh can reconcile the unknown result.
            }
          }
          return { count, cause }
        }
        if (generation.current !== token) return
        update(voice, 'deleted')
        count++
        notify(voice)
      }
      return { count }
    } finally {
      reserved.current.clear()
      active.current = false
      setRunning(false)
    }
  }, [isDeleted, reconcile])
  return useMemo(() => ({
    entries, running, stopping, reset, dismiss, stop, start, reconcile, needsCheck, isBlocked, snapshotToken, removeTemporary,
  }), [entries, running, stopping, reset, dismiss, stop, start, reconcile, needsCheck, isBlocked, snapshotToken, removeTemporary])
}
