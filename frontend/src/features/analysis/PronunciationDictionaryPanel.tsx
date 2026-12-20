import { LoaderCircle } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ApiClientError } from '@/api/client'
import type { DocumentDetail } from '@/api/contracts'
import { cancelTask, streamTaskProgress } from '@/api/tasks'
import { generateDictionary, normalizeReadingDictionary, resolveDictionary, validReadingEntry, type DictionaryContext, type ReadingDictionary, type ReadingEntry, type ReadingResolution } from '@/api/pronunciation'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { isGeminiAccessError, localizeUiError, toUiError, type GeminiAccessErrorCode } from '@/i18n/errors'

type DictionaryMessage = '' | GeminiAccessErrorCode | `dictionary.${'importUnavailable' | 'failed' | 'resolveFailed' | 'resultNotApplied' | 'partial' | 'completed' | 'cancelled' | 'cancelling' | 'cancelFailed'}`

type Props = {
  document: DocumentDetail
  importTaskId?: string
  canEdit: boolean
  onChange?: (dictionary: ReadingDictionary, source_fountain?: string) => void
}

export function PronunciationDictionaryPanel({ document, importTaskId, canEdit, onChange }: Props) {
  const { t } = useTranslation(['analysis', 'common'])
  const { t: tErrors } = useTranslation('errors')
  const dictionary = normalizeReadingDictionary(document.pronunciation_dictionary)
  const entries = dictionary.entries
  const context: DictionaryContext = importTaskId ? { type: 'import', import_task_id: importTaskId } : { type: 'document', document_id: document.document_id }
  const identity = JSON.stringify(context)
  const revision = JSON.stringify(document)
  const revisionRef = useRef(revision)
  const generationRef = useRef<{ controller: AbortController; taskId?: string; revision: string } | undefined>(undefined)
  const [form, setForm] = useState<ReadingEntry>()
  const [formError, setFormError] = useState(false)
  const [resolution, setResolution] = useState<{ revision: string; value: ReadingResolution }>()
  const [message, setMessage] = useState<DictionaryMessage>(dictionary.initialization === 'failed' ? 'dictionary.failed' : dictionary.initialization === 'partial' ? 'dictionary.partial' : '')
  const [unavailableContext, setUnavailableContext] = useState<string>()
  const importUnavailable = unavailableContext === identity
  const reportError = (error: unknown) => {
    const { code } = toUiError(error, 'HTTP_ERROR')
    if (context.type === 'import' && error instanceof ApiClientError && error.code === 'TASK_NOT_FOUND') {
      setUnavailableContext(identity)
      setMessage('dictionary.importUnavailable')
    } else {
      setMessage(isGeminiAccessError(code) ? code : 'dictionary.failed')
    }
  }
  const [generating, setGenerating] = useState(false)

  useEffect(() => { revisionRef.current = revision }, [revision])
  useEffect(() => () => {
    const active = generationRef.current
    generationRef.current = undefined
    active?.controller.abort()
    if (active?.taskId) void cancelTask(active.taskId).catch(() => undefined)
  }, [identity])
  useEffect(() => {
    if (!entries.length) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      void resolveDictionary(context, document.source_fountain, dictionary, controller.signal, document.source_language).then((value) => {
        if (!controller.signal.aborted) setResolution({ revision, value })
      }).catch((error: unknown) => { if (!controller.signal.aborted) { if (error instanceof ApiClientError && error.code === 'TASK_NOT_FOUND' && context.type === 'import') reportError(error); else setMessage('dictionary.resolveFailed') } })
    }, 200)
    return () => { window.clearTimeout(timer); controller.abort() }
    // The serialized revision includes the entire source and dictionary snapshot.
    // oxlint-disable-next-line react-hooks/exhaustive-deps
  }, [revision, identity, t])


  const apply = (value: ReadingDictionary, source_fountain?: string) => { if (canEdit) onChange?.(value, source_fountain) }
  const saveEntry = () => {
    if (!form || !canEdit) return
    const entry = { ...form, scope: { type: 'document' as const }, surface: form.surface.trim(), reading: form.reading?.trim() || null }
    const duplicate = entries.some((e) => e.id !== entry.id && e.surface === entry.surface && e.language_code === entry.language_code)
    if (!validReadingEntry(entry) || duplicate || (!entries.some((e) => e.id === entry.id) && entries.length >= 500)) { setFormError(true); return }
    apply({ ...dictionary, entries: entries.some((e) => e.id === entry.id) ? entries.map((e) => e.id === entry.id ? entry : e) : [...entries, entry] })
    setForm(undefined); setFormError(false)
  }
  const generate = async () => {
    if (!canEdit || importUnavailable || generationRef.current) return
    const request = { controller: new AbortController(), revision, taskId: undefined as string | undefined }
    generationRef.current = request
    setGenerating(true); setMessage('')
    try {
      const accepted = await generateDictionary(context, document.source_fountain, dictionary, request.controller.signal, document.source_language)
      request.taskId = accepted.task_id
      if (generationRef.current !== request) { void cancelTask(accepted.task_id).catch(() => undefined); return }
      await streamTaskProgress(accepted.task_id, {
        onCompleted: (event) => {
          if (generationRef.current !== request) return
          const result = event.pronunciation_dictionary
          if (revisionRef.current !== request.revision || !result) { setMessage('dictionary.resultNotApplied'); return }
          apply(normalizeReadingDictionary(result.dictionary), result.source_fountain ?? undefined)
          setMessage(`dictionary.${result.dictionary.initialization === 'failed' ? 'failed' : result.dictionary.initialization === 'partial' ? 'partial' : 'completed'}`)
        },
        onCancelled: () => { if (generationRef.current === request) setMessage('dictionary.cancelled') },
        onError: (event) => { if (generationRef.current === request) reportError(event) },
      }, undefined, request.controller.signal)
    } catch (error) { if (generationRef.current === request && !request.controller.signal.aborted) reportError(error) }
    finally { if (generationRef.current === request) { generationRef.current = undefined; setGenerating(false) } }
  }
  const stop = async () => {
    const active = generationRef.current
    if (!active?.taskId) return
    try { await cancelTask(active.taskId); setMessage('dictionary.cancelling') }
    catch { setMessage('dictionary.cancelFailed') }
  }
  const currentResolution = resolution?.revision === revision ? resolution.value : undefined
  const editingExisting = form && entries.some((entry) => entry.id === form.id)
  const editor = form && (<fieldset className="space-y-2 rounded border p-3" disabled={!canEdit}>
      <label className="grid grid-cols-[9.5rem_minmax(0,1fr)] items-center gap-2 text-sm"><span className="whitespace-nowrap">{t('dictionary.surface')}</span><Input className="min-w-0" value={form.surface} onChange={(e) => setForm({ ...form, surface: e.target.value })} /></label>
      <label className="grid grid-cols-[9.5rem_minmax(0,1fr)] items-center gap-2 text-sm"><span className="whitespace-nowrap">{t('dictionary.language')}</span><select className="min-w-0 w-full rounded border bg-background px-2 py-1.5" value={form.language_code} onChange={(e) => setForm({ ...form, language_code: e.target.value as ReadingEntry['language_code'], reading_format: e.target.value === 'ja-JP' ? 'kana' : 'letter_spelling', reading: null })}><option value="ja-JP">{t('dictionary.languageJapanese')}</option><option value="en-US">{t('dictionary.languageEnglish')}</option></select></label>
      <label className="grid grid-cols-[9.5rem_minmax(0,1fr)] items-center gap-2 text-sm"><span className="whitespace-nowrap">{t('dictionary.format')}</span><select className="min-w-0 w-full rounded border bg-background px-2 py-1.5" value={form.reading_format} onChange={(e) => setForm({ ...form, reading_format: e.target.value as ReadingEntry['reading_format'] })}>{form.language_code === 'ja-JP' ? <option value="kana">{t('dictionary.kana')}</option> : <><option value="letter_spelling">{t('dictionary.letters')}</option><option value="english_respelling">{t('dictionary.respelling')}</option></>}</select></label>
      <label className="grid grid-cols-[9.5rem_minmax(0,1fr)] items-center gap-2 text-sm"><span className="whitespace-nowrap">{t('dictionary.reading')}</span><Input className="min-w-0" value={form.reading ?? ''} onChange={(e) => setForm({ ...form, reading: e.target.value || null })} /></label>
      <p className="text-xs text-muted-foreground">{t('dictionary.readingHelp')}</p>
      {formError && <p role="alert" className="text-sm text-destructive">{t('dictionary.invalid')}</p>}
      <div className="flex items-center gap-2">{entries.some((entry) => entry.id === form.id) && <Button onClick={() => { apply({ ...dictionary, entries: entries.filter((entry) => entry.id !== form.id) }); setForm(undefined); setMessage('') }} size="sm" variant="destructive">{t('dictionary.delete')}</Button>}<div className="ml-auto flex gap-2"><Button onClick={() => setForm(undefined)} size="sm" variant="outline">{t('common:actions.cancel')}</Button><Button onClick={saveEntry} size="sm">{t('common:actions.ok')}</Button></div></div>
    </fieldset>)
  const renderEntry = (entry: ReadingEntry) => {
      if (form?.id === entry.id) return <li key={entry.id}>{editor}</li>
      const problems = currentResolution?.diagnostics.filter((d) => d.entry_id === entry.id) ?? []
      return <li className="flex items-start justify-between gap-3 rounded border p-3 text-sm" key={entry.id}>
        <div className="min-w-0 space-y-1 break-words">
        <p><strong>{entry.surface}</strong> → {entry.reading ?? t('dictionary.unresolved')} <span className="text-xs text-muted-foreground">{entry.language_code} / {t(entry.reading_format === 'kana' ? 'dictionary.kana' : entry.reading_format === 'letter_spelling' ? 'dictionary.letters' : 'dictionary.respelling')}</span></p>
        {problems.some((p) => p.reason !== 'unresolved') && <p className="text-xs">{[...new Set(problems.filter((p) => p.reason !== 'unresolved').map((d) => t(`dictionary.reason.${d.reason}`, { defaultValue: t('dictionary.review') })))].join(' / ')}</p>}
        </div>
        <div className="flex max-w-[55%] shrink-0 flex-wrap justify-end gap-1"><Button disabled={!canEdit} onClick={() => { setMessage(''); setForm(structuredClone(entry)); setFormError(false) }} size="sm" variant="outline">{t('dictionary.edit')}</Button></div>
      </li>
  }
  return <section className="space-y-3 p-3" aria-label={t('dictionary.title')}>
    <p className="break-words text-xs text-muted-foreground">{t('dictionary.inlineHelp')} <code>{'{{人気|ひとけ}}'}</code> / <code>{'{{API|A P I}}'}</code> / <code>{'{{NASA|NAS-uh}}'}</code></p>
    <div className="flex flex-wrap gap-2"><Button disabled={!canEdit || generating || importUnavailable} onClick={() => { void generate() }} size="sm" variant="outline">{t('dictionary.generate')}</Button><Button disabled={!canEdit || entries.length >= 500} onClick={() => { setMessage(''); setForm({ id: crypto.randomUUID(), surface: '', reading: null, language_code: 'ja-JP', reading_format: 'kana', scope: { type: 'document' } }); setFormError(false) }} size="sm" variant="outline">{t('dictionary.add')}</Button></div>
    {generating && <div role="status" className="flex items-center gap-3 text-sm"><LoaderCircle aria-hidden="true" className="size-4 animate-spin" /><span>{t('dictionary.progress')}</span><Button onClick={() => { void stop() }} size="xs" variant="outline">{t('dictionary.stop')}</Button></div>}
    {message && <div role="status" className="flex items-start justify-between gap-2 text-sm"><p>{isGeminiAccessError(message) ? localizeUiError(tErrors, { code: message }).message : t(message)}</p><Button onClick={() => setMessage('')} size="xs" variant="outline">{t('dictionary.dismiss')}</Button></div>}
    {form && !editingExisting && editor}
    <ul className="space-y-2">{entries.map(renderEntry)}</ul>
  </section>
}
