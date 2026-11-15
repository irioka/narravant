import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'
import { ApiClientError } from '@/api/client'
import type { DocumentDetail } from '@/api/contracts'
import { emptyReadingDictionary, generateDictionary, normalizeReadingDictionary, resolveDictionary, validReadingEntry, type ReadingDictionary, type ReadingEntry } from '@/api/pronunciation'
import { streamTaskProgress, type TaskStreamCallbacks } from '@/api/tasks'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { PronunciationDictionaryPanel } from './PronunciationDictionaryPanel'

vi.mock('@/api/pronunciation', async (original) => ({ ...await original<typeof import('@/api/pronunciation')>(), generateDictionary: vi.fn(), resolveDictionary: vi.fn() }))
vi.mock('@/api/tasks', () => ({ streamTaskProgress: vi.fn(), cancelTask: vi.fn(async () => ({})) }))

const source = 'Title: T\n\n.INT\n\n人気の店と人気のない道。'
function documentWith(dictionary: ReadingDictionary = emptyReadingDictionary()) {
  return { document_id: 'synthetic-doc', source_fountain: source, pronunciation_dictionary: dictionary } as DocumentDetail
}
function setup(dictionary = emptyReadingDictionary(), canEdit = true, importTaskId?: string, options?: { source?: string; locale?: 'ja' | 'en' }) {
  const changed = vi.fn()
  function Harness() {
    const [document, setDocument] = useState({ ...documentWith(dictionary), source_fountain: options?.source ?? source })
    return <PronunciationDictionaryPanel document={document} importTaskId={importTaskId} canEdit={canEdit} onChange={(value, source_fountain) => { changed(value, source_fountain); setDocument({ ...document, pronunciation_dictionary: value, source_fountain: source_fountain ?? document.source_fountain }) }} />
  }
  const runtime = createLocaleRuntime({ initialLocale: options?.locale ?? 'ja' })
  render(<LocaleProvider runtime={runtime}><Harness /></LocaleProvider>)
  return { user: userEvent.setup(), changed, runtime }
}

function documentEntry(surface = '人気', language_code: 'ja-JP' | 'en-US' = 'ja-JP', reading: string | null = null) {
  return { id: crypto.randomUUID(), surface, reading, language_code, reading_format: language_code === 'ja-JP' ? 'kana' as const : 'letter_spelling' as const,
    scope: { type: 'document' as const } }
}

it.each([
  ['ja-JP', 'kana', '・'],
  ['ja-JP', 'kana', 'ー'],
  ['en-US', 'english_respelling', '---'],
  ['en-US', 'english_respelling', "'"],
] as const)('rejects symbol-only pronunciation without applying it: %s / %s / %s', (language_code, reading_format, reading) => {
  const entry: ReadingEntry = { ...documentEntry('Synthetic', language_code, reading), reading_format }
  expect(validReadingEntry(entry)).toBe(false)
  expect(normalizeReadingDictionary({ ...emptyReadingDictionary(), entries: [entry] }).entries).toEqual([])
})

it('excludes unsupported dictionary entries without rendering an explanation', () => {
  const invalid = { id: crypto.randomUUID(), surface: '無効語', reading: 'むこうご',
    language_code: 'ja-JP', reading_format: 'kana', scope: { type: 'occurrence' } }
  setup({ ...emptyReadingDictionary(), entries: [invalid] } as unknown as ReadingDictionary)
  expect(screen.queryByText('無効語')).not.toBeInTheDocument()
  expect(screen.queryByText(/旧形式|互換/)).not.toBeInTheDocument()
  expect(screen.queryByText(/辞書は空です/)).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '発音辞書を自動作成' })).toBeInTheDocument()
})

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(resolveDictionary).mockResolvedValue({ source_sha256: 'a'.repeat(64), utterances: [], diagnostics: [] })
})
afterEach(cleanup)

describe('document reading dictionary', () => {
  it('always refers to pronunciations, edits locally, preserves null readings, and keeps initialization after deleting all entries', async () => {
    const { user, changed } = setup({ ...emptyReadingDictionary(), initialization: 'completed' })
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    expect(generateDictionary).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '語を追加' }))
    await user.type(screen.getByLabelText('語'), '東海林')
    await user.click(screen.getByRole('button', { name: 'OK' }))
    const first = changed.mock.calls.at(-1)![0] as ReadingDictionary
    expect(first.entries?.[0].reading).toBeNull()
    await user.click(screen.getByRole('button', { name: '修正' }))
    await user.type(screen.getByLabelText('発音', { exact: true }), 'しょうじ')
    await user.click(screen.getByRole('button', { name: 'OK' }))
    await user.click(screen.getByRole('button', { name: '修正' }))
    await user.click(screen.getByRole('button', { name: '削除' }))
    expect(changed.mock.calls.at(-1)![0]).toMatchObject({ initialization: 'completed', entries: [] })
    expect(generateDictionary).not.toHaveBeenCalled()
    expect(first.entries).toHaveLength(1)
  })

  it('rejects kana in English and accepts separate letter spelling', async () => {
    const { user, changed } = setup()
    await user.click(screen.getByRole('button', { name: '語を追加' }))
    await user.type(screen.getByLabelText('語'), 'API')
    await user.selectOptions(screen.getByLabelText('言語'), 'en-US')
    await user.type(screen.getByLabelText('発音', { exact: true }), 'エーピーアイ')
    await user.click(screen.getByRole('button', { name: 'OK' }))
    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(changed).not.toHaveBeenCalled()
    await user.clear(screen.getByLabelText('発音', { exact: true }))
    await user.type(screen.getByLabelText('発音', { exact: true }), 'A P I')
    await user.click(screen.getByRole('button', { name: 'OK' }))
    expect(changed.mock.calls.at(-1)![0].entries[0]).toMatchObject({ reading: 'A P I', language_code: 'en-US' })
  })

  it('does not apply a delayed AI result over a user edit', async () => {
    let callbacks: TaskStreamCallbacks | undefined
    let finish: (() => void) | undefined
    vi.mocked(generateDictionary).mockResolvedValue({ task_id: 'synthetic-task', task_type: 'pronunciation_dictionary', status: 'queued' })
    vi.mocked(streamTaskProgress).mockImplementation(async (_task, incoming) => { callbacks = incoming; await new Promise<void>((resolve) => { finish = resolve }) })
    const { user, changed } = setup()
    await user.click(screen.getByRole('button', { name: '発音辞書を自動作成' }))
    await waitFor(() => expect(callbacks).toBeDefined())
    await user.click(screen.getByRole('button', { name: '語を追加' }))
    await user.type(screen.getByLabelText('語'), '東海林')
    await user.click(screen.getByRole('button', { name: 'OK' }))
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(1))
    callbacks?.onCompleted?.({ pronunciation_dictionary: { source_fountain: null, dictionary: { ...emptyReadingDictionary(), initialization: 'completed' }, input_source_sha256: 'a'.repeat(64), input_dictionary_sha256: 'b'.repeat(64), completed_windows: 1, planned_windows: 1, diagnostics: [] } })
    finish?.()
    await waitFor(() => expect(screen.getByText(/編集中の内容が変わったため/)).toBeInTheDocument())
    expect(changed).toHaveBeenCalledTimes(1)
    expect(screen.getByText('東海林')).toBeInTheDocument()
  })

  it('has no write actions in read-only mode', () => {
    setup(emptyReadingDictionary(), false)
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '語を追加' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '発音辞書を自動作成' })).toBeDisabled()
    expect(generateDictionary).not.toHaveBeenCalled()
  })

  it('explains an unavailable Import session without discarding edits or retrying generation', async () => {
    const entry = { id: crypto.randomUUID(), surface: '東海林', language_code: 'ja-JP' as const, reading: 'しょうじ', reading_format: 'kana' as const, scope: { type: 'document' as const } }
    vi.mocked(generateDictionary).mockRejectedValue(new ApiClientError(404, 'TASK_NOT_FOUND', 'private task detail'))
    const { user, changed } = setup({ ...emptyReadingDictionary(), entries: [entry] }, true, 'synthetic-expired-import')
    await user.click(screen.getByRole('button', { name: '発音辞書を自動作成' }))
    await screen.findByText(/Import下書きを利用できません/)
    expect(screen.getByText(/ExportからNative JSON/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '発音辞書を自動作成' })).toBeDisabled()
    expect(screen.getByText('しょうじ', { exact: false })).toBeInTheDocument()
    expect(changed).not.toHaveBeenCalled()
    expect(generateDictionary).toHaveBeenCalledTimes(1)
    expect(streamTaskProgress).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: '修正' })).toBeEnabled()
  })
})









it.each(['en', 'ja'] as const)('retranslates a displayed generation failure after changing from %s', async (locale) => {
  vi.mocked(generateDictionary).mockRejectedValue(new Error('synthetic failure'))
  const { user, runtime } = setup(emptyReadingDictionary(), true, undefined, { locale })
  await user.click(screen.getByRole('button', { name: locale === 'en' ? 'Generate pronunciation dictionary' : '発音辞書を自動作成' }))
  const english = 'Could not create suggestions. The source and existing dictionary were kept.'
  const japanese = '候補を作成できませんでした。本文と既存の辞書は保持しています。'
  await screen.findByText(locale === 'en' ? english : japanese)
  await act(async () => { await runtime.i18n.changeLanguage(locale === 'en' ? 'ja' : 'en') })
  expect(screen.getByText(locale === 'en' ? japanese : english)).toBeInTheDocument()
  expect(screen.queryByText(locale === 'en' ? english : japanese)).not.toBeInTheDocument()
})

it('replaces the persistent failed heading with a dismissible notice and clears it on another attempt', async () => {
  const { user, runtime } = setup({ ...emptyReadingDictionary(), initialization: 'failed' })
  expect(screen.queryByText('候補作成に失敗')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '通知を閉じる' })).toHaveAttribute('data-size', 'xs')
  await user.click(screen.getByRole('button', { name: '通知を閉じる' }))
  expect(screen.queryByText(/候補を作成できませんでした/)).not.toBeInTheDocument()
  vi.mocked(generateDictionary).mockResolvedValue({ task_id: 'synthetic-retry', task_type: 'pronunciation_dictionary', status: 'queued' })
  let finish!: () => void
  vi.mocked(streamTaskProgress).mockImplementationOnce(async () => { await new Promise<void>((resolve) => { finish = resolve }) })
  await user.click(screen.getByRole('button', { name: '発音辞書を自動作成' }))
  await waitFor(() => expect(finish).toBeDefined())
  expect(screen.getByRole('button', { name: '中止' })).toHaveAttribute('data-variant', 'outline')
  expect(screen.getByRole('button', { name: '中止' })).toHaveAttribute('data-size', 'xs')
  await act(async () => { await runtime.i18n.changeLanguage('en') })
  expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  expect(screen.queryByText(/候補を作成できませんでした/)).not.toBeInTheDocument()
  await act(async () => { finish() })
})

it('keeps Delete inside an existing entry editor and gives Cancel a visible outline', async () => {
  const entry = { id: crypto.randomUUID(), surface: '東海林', language_code: 'ja-JP' as const, reading: 'しょうじ', reading_format: 'kana' as const, scope: { type: 'document' as const } }
  const { user, changed } = setup({ ...emptyReadingDictionary(), entries: [entry] })
  expect(screen.queryByRole('button', { name: '削除' })).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '修正' }))
  const form = screen.getByRole('group')
  expect(within(form).getByRole('button', { name: 'キャンセル' })).toHaveAttribute('data-variant', 'outline')
  await user.click(within(form).getByRole('button', { name: '削除' }))
  expect(changed.mock.calls.at(-1)![0].entries).toEqual([])
  expect(screen.queryByRole('group')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '語を追加' }))
  expect(within(screen.getByRole('group')).queryByRole('button', { name: '削除' })).not.toBeInTheDocument()
})


it.each(['ja', 'en'] as const)('keeps edits local until OK and discards cancelled input (%s)', async (locale) => {
  const entry = documentEntry('人気', 'ja-JP', 'にんき')
  const { user, changed } = setup({ ...emptyReadingDictionary(), entries: [entry] }, true, undefined, { locale })
  const edit = locale === 'ja' ? '修正' : 'Edit'
  const pronunciation = locale === 'ja' ? '発音' : 'Pronunciation'
  const cancel = locale === 'ja' ? 'キャンセル' : 'Cancel'
  await user.click(screen.getByRole('button', { name: edit }))
  await user.clear(screen.getByLabelText(pronunciation))
  await user.type(screen.getByLabelText(pronunciation), 'ひとけ')
  expect(changed).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: cancel }))
  expect(changed).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: edit }))
  expect(screen.getByLabelText(pronunciation)).toHaveValue('にんき')
  await user.clear(screen.getByLabelText(pronunciation))
  await user.type(screen.getByLabelText(pronunciation), 'ひとけ')
  expect(changed).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: 'OK' }))
  expect(changed).toHaveBeenCalledTimes(1)
  expect(changed.mock.calls[0][0].entries[0]).toMatchObject({ id: entry.id, reading: 'ひとけ' })
})

it('edits in place with Delete on the left and Cancel then OK on the right', async () => {
  const common = documentEntry('人気', 'ja-JP', 'にんき')
  const second = documentEntry('東海林', 'ja-JP', 'しょうじ')
  const { user } = setup({ ...emptyReadingDictionary(), entries: [common, second] })
  await user.click(within(screen.getAllByRole('listitem')[1]).getByRole('button', { name: '修正' }))
  const form = screen.getByLabelText('語').closest('fieldset')!
  expect(screen.getAllByRole('listitem')).toHaveLength(2)
  expect(screen.getAllByRole('listitem')[1]).toContainElement(form)
  expect(screen.queryByLabelText('適用範囲')).not.toBeInTheDocument()
  const [remove, cancel, confirm] = within(form).getAllByRole('button')
  expect([remove.textContent, cancel.textContent, confirm.textContent]).toEqual(['削除', 'キャンセル', 'OK'])
  expect(cancel.parentElement).toHaveClass('ml-auto')
  expect(confirm.parentElement).toBe(cancel.parentElement)
  expect(remove.parentElement).toBe(cancel.parentElement?.parentElement)
  await user.click(within(form).getByRole('button', { name: 'キャンセル' }))
  expect(within(screen.getAllByRole('listitem')[1]).getByRole('button', { name: '修正' })).toBeInTheDocument()
})




it.each([
  ['en', ['Japanese', 'English']],
  ['ja', ['日本語', '英語']],
] as const)('orders fields and localizes pronunciation-language options in %s', async (locale, labels) => {
  const { user, runtime } = setup(emptyReadingDictionary(), true, undefined, { locale })
  await user.click(screen.getByRole('button', { name: locale === 'en' ? 'Add word' : '語を追加' }))
  const fields = (locale === 'en' ? ['Word', 'Language', 'Pronunciation format', 'Pronunciation'] : ['語', '言語', '発音の形式', '発音']).map((name) => screen.getByLabelText(name, { exact: true }))
  for (let index = 1; index < fields.length; index++) expect(fields[index - 1].compareDocumentPosition(fields[index]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  const language = screen.getByLabelText(locale === 'en' ? 'Language' : '言語')
  expect(within(language).getAllByRole('option').map((option) => option.textContent)).toEqual(labels)
  await act(async () => { await runtime.i18n.changeLanguage(locale === 'en' ? 'ja' : 'en') })
  expect(within(language).getAllByRole('option').map((option) => option.textContent)).toEqual(locale === 'en' ? ['日本語', '英語'] : ['Japanese', 'English'])
})


it('applies generated source and global dictionary together and registers only document-wide entries', async () => {
  const outputSource = source.replace('人気のない', '{{人気|ひとけ}}のない')
  vi.mocked(generateDictionary).mockResolvedValue({ task_id: 'synthetic-atomic', task_type: 'pronunciation_dictionary', status: 'queued' })
  const global = { ...documentEntry('人気', 'ja-JP', 'にんき'), scope: { type: 'document' as const } }
  vi.mocked(streamTaskProgress).mockImplementationOnce(async (_task, callbacks) => {
    callbacks.onCompleted?.({ pronunciation_dictionary: { source_fountain: outputSource, dictionary: { ...emptyReadingDictionary(), initialization: 'completed', entries: [global] },
      input_source_sha256: 'a'.repeat(64), input_dictionary_sha256: 'b'.repeat(64), completed_windows: 1, planned_windows: 1, diagnostics: [] } })
  })
  const { user, changed } = setup()
  await user.click(screen.getByRole('button', { name: '発音辞書を自動作成' }))
  await waitFor(() => expect(changed).toHaveBeenCalledTimes(1))
  expect(changed.mock.calls[0][1]).toBe(outputSource)
  expect(changed.mock.calls[0][0].entries).toEqual([global])
  await user.click(screen.getByRole('button', { name: '語を追加' }))
  expect(screen.queryByLabelText('適用範囲')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '本文内の箇所を探す' })).not.toBeInTheDocument()
  await user.type(screen.getByLabelText('語'), '東海林')
  await user.type(screen.getByLabelText('発音', { exact: true }), 'しょうじ')
  await user.click(screen.getByRole('button', { name: 'OK' }))
  expect(changed.mock.calls.at(-1)![0].entries.every((entry: ReadingEntry) => entry.scope?.type === 'document')).toBe(true)
})

it('shows an animated spinner until generation finishes and keeps the partial notice concise', async () => {
  vi.mocked(generateDictionary).mockResolvedValue({ task_id: 'synthetic-task', task_type: 'pronunciation_dictionary', status: 'queued' })
  let finish!: () => void
  vi.mocked(streamTaskProgress).mockImplementationOnce(async (_task, callbacks) => {
    await new Promise<void>((resolve) => { finish = () => {
      callbacks.onCompleted?.({ pronunciation_dictionary: { source_fountain: null, dictionary: { ...emptyReadingDictionary(), initialization: 'partial' }, input_source_sha256: 'a'.repeat(64), input_dictionary_sha256: 'b'.repeat(64), completed_windows: 1, planned_windows: 2, diagnostics: [] } })
      resolve()
    } })
  })
  const { user } = setup(emptyReadingDictionary(), true, undefined, { locale: 'en' })
  await user.click(screen.getByRole('button', { name: /Generate pronunciation/ }))
  const status = screen.getByRole('status')
  expect(status.querySelector('svg.animate-spin')).toBeInTheDocument()
  expect(status).toHaveTextContent('Creating')
  expect(within(status).getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  await act(async () => { finish() })
  await waitFor(() => expect(screen.queryByText('Creating')).not.toBeInTheDocument())
  expect(screen.getByText('Some suggestions were created.')).toBeInTheDocument()
  expect(screen.queryByText(/Part of the source remains unprocessed/)).not.toBeInTheDocument()
})

it('uses Not specified without document-wide, unapplied, or provenance labels', () => {
  setup({ ...emptyReadingDictionary(), entries: [documentEntry('人気')] }, true, undefined, { locale: 'en' })
  const row = screen.getByRole('listitem')
  expect(row).toHaveTextContent('Not specified')
  expect(row).not.toHaveTextContent(/Document-wide|Uncertain|unapplied|AI suggestion|User specified/)
})
