import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { ApiClientError } from '@/api/client'
import { createVoice, type CreateVoiceInput, VOICE_LIMIT_EXCEEDED, type VoiceSummary } from '@/api/voices'
import { isGeminiCredentialError, localizeUiError, toUiError } from '@/i18n/errors'
import { upsertVoiceAssignment, voiceLibraryKey, type VoiceAssignment } from './voice-assignments'
import { useVoiceLibrary } from './VoiceLibraryProvider'
import { voiceCreationFailure, type VoiceCreationFailure } from './voice-creation-errors'

/** 編集中の割当と、このダイアログで生成した声の所有権を別々に保持する。 */
export function useEditorVoiceDraft({ assignments, voiceCast, documentId, isDraft, onCreationFailed, onLimitExceeded, onDeleted }: {
  assignments: VoiceAssignment[]
  voiceCast?: CreateVoiceInput['voice_cast']
  documentId: string
  documentTitle: string
  isDraft: boolean
  onCreationFailed: (failure: VoiceCreationFailure) => void
  onLimitExceeded: () => void
  onDeleted: (voiceId: string) => void
}) {
  const { t } = useTranslation('analysis')
  const { t: tErrors } = useTranslation('errors')
  const { rememberCreatedVoice, deletion, isDeleted, isCurrentSession } = useVoiceLibrary()
  const [pending, setPending] = useState<VoiceAssignment>()
  const pendingRef = useRef<VoiceAssignment | undefined>(undefined)
  const generated = useRef<VoiceAssignment | undefined>(undefined)
  const protectedIds = useRef(new Set(assignments.flatMap(({ voice_id }) => voice_id ? [voiceLibraryKey(voice_id)] : [])))
  const running = useRef<Promise<boolean> | undefined>(undefined)
  const closing = useRef(false)
  const [busy, setBusy] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [generating, setGenerating] = useState(false)
  const [error, setError] = useState('')

  const reportDeleteError = (cause: unknown) => {
    const detail = toUiError(cause, 'HTTP_ERROR')
    setError(isGeminiCredentialError(detail.code) ? localizeUiError(tErrors, detail).message : t('voices.temporaryDeleteFailed'))
  }

  const updatePending = (value?: VoiceAssignment) => {
    pendingRef.current = value
    setPending(value)
  }

  const forgetDeleted = (voiceId: string) => {
    const key = voiceLibraryKey(voiceId)
    if (voiceLibraryKey(generated.current?.voice_id ?? '') === key) generated.current = undefined
    if (voiceLibraryKey(pendingRef.current?.voice_id ?? '') === key) updatePending(undefined)
  }

  const deleteGenerated = async () => {
    const voice = generated.current
    if (!isCurrentSession() || !voice?.voice_id) return
    // Assignした既存声や、開く前の割当を削除対象にしてはならない。
    if (protectedIds.current.has(voiceLibraryKey(voice.voice_id))) return
    if (isDeleted(voice.voice_id)) {
      forgetDeleted(voice.voice_id)
      return
    }
    await deletion.removeTemporary(voice.voice_id)
    if (!isCurrentSession()) return
    forgetDeleted(voice.voice_id)
    onDeleted(voice.voice_id)
  }

  const execute = (action: () => Promise<void>): Promise<boolean> => {
    if (!isCurrentSession() || running.current || closing.current) return Promise.resolve(false)
    setBusy(true)
    setError('')
    const request = (async () => {
      try {
        await action()
        return true
      } catch (cause) {
        reportDeleteError(cause)
        return false
      } finally {
        running.current = undefined
        setBusy(false)
      }
    })()
    running.current = request
    return request
  }

  const generate = (speaker: string, traits: string) => execute(async () => {
    await deleteGenerated()
    if (!isCurrentSession()) return
    setGenerating(true)
    try {
      const input = { speaker, voice_traits: traits, voice_cast: voiceCast }
      const result = isDraft
        ? await createVoice(documentId, input, undefined, true)
        : await createVoice(documentId, input)
      if (!isCurrentSession()) return
      rememberCreatedVoice(result)
      const assignment = { speaker: result.speaker, voice_id: result.voice_id, voice_traits: result.voice_traits }
      if (result.registry_sync_pending) toast.warning(t('voices.registrySyncPending'))
      if (result.voice_id && !protectedIds.current.has(voiceLibraryKey(result.voice_id))) generated.current = assignment
      updatePending(assignment)
    } catch (cause) {
      if (!isCurrentSession()) return
      const detail = toUiError(cause, 'HTTP_ERROR')
      if (isGeminiCredentialError(detail.code)) setError(localizeUiError(tErrors, detail).message)
      else if (cause instanceof ApiClientError && cause.code === VOICE_LIMIT_EXCEEDED) onLimitExceeded()
      else onCreationFailed(voiceCreationFailure(cause, speaker))
    } finally {
      setGenerating(false)
    }
  })

  const assign = (voice: VoiceSummary, speaker: string, traits: string) => execute(async () => {
    if (voiceLibraryKey(generated.current?.voice_id ?? '') !== voiceLibraryKey(voice.voice_id)) await deleteGenerated()
    if (!isCurrentSession()) return
    updatePending({ speaker, voice_id: voice.voice_id, voice_traits: voice.voice_traits ?? traits })
  })

  const cancel = async (onClose: () => void) => {
    if (closing.current) return
    closing.current = true
    setCancelling(true)
    setError('')
    // 作成応答が返る前に閉じず、返った声IDを削除してから編集を破棄する。
    await running.current
    try {
      await deleteGenerated()
      if (!isCurrentSession()) return
      updatePending(undefined)
      onClose()
    } catch (cause) {
      reportDeleteError(cause)
    } finally {
      closing.current = false
      setCancelling(false)
    }
  }

  const save = (onSave: (assignment?: VoiceAssignment) => boolean | void) => {
    if (!isCurrentSession() || running.current || closing.current) return
    if (onSave(pendingRef.current) !== false) generated.current = undefined
  }

  return {
    assignments: pending ? upsertVoiceAssignment(assignments, pending) : assignments,
    pending, generate, assign, cancel, save, forgetDeleted, error, generating, busy: busy || cancelling, cancelling,
    pendingDeletion: pending?.voice_id && (deletion.isBlocked(pending.voice_id) || isDeleted(pending.voice_id)),
  }
}
