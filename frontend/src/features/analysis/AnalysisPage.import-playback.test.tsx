import { VoiceLibraryProvider } from '@/features/analysis/VoiceLibraryProvider'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { getDocument, getVersions, getImportGenerationOptions, importDocument, saveImportDraft, updateDocument } from '@/api/documents'
import { streamTaskProgress } from '@/api/tasks'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createVoice } from '@/api/voices'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { AnalysisPage } from './AnalysisPage'
import { ImportSessionProvider } from './ImportSessionProvider'
import * as scriptScroll from './script-scroll'

import { startImportFromDialog, testImportOptions } from './import-test-helpers'
vi.mock('@/api/documents', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/documents')>(),
  getImportGenerationOptions: vi.fn(), importDocument: vi.fn(), getDocument: vi.fn(), getVersions: vi.fn(),
  saveImportDraft: vi.fn(), updateDocument: vi.fn(),
}))
vi.mock('@/api/tasks', () => ({ streamTaskProgress: vi.fn(), cancelTask: vi.fn() }))
vi.mock('@/api/voices', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/voices')>(), createVoice: vi.fn(),
}))
vi.mock('./DocumentList', () => ({ DocumentList: () => null }))
const { renderTabs } = vi.hoisted(() => ({ renderTabs: vi.fn((_props: import('./AnalysisTabsPanel').AnalysisTabsPanelProps) => null) }))
vi.mock('./AnalysisTabsPanel', () => ({ AnalysisTabsPanel: renderTabs }))
vi.mock('@/components/NarravantHeader', () => ({ NarravantHeader: ({ actions }: { actions: ReactNode }) => <TooltipProvider>{actions}</TooltipProvider> }))
vi.mock('./TaskProgressDialog', () => ({ TaskProgressDialog: () => null }))
vi.mock('react-resizable-panels', () => ({
  Group: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Panel: ({ children }: { children: ReactNode }) => <div>{children}</div>, Separator: () => null,
}))

class DraftWebSocket {
  static instances: DraftWebSocket[] = []
  readyState = 1
  sentMessages: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  url: string
  constructor(url: string) {
    this.url = url
    DraftWebSocket.instances.push(this)
    setTimeout(() => this.onopen?.(), 0)
  }
  send(message: string) { this.sentMessages.push(message) }
  close() { this.readyState = 3 }
}

beforeEach(() => vi.mocked(getImportGenerationOptions).mockResolvedValue(testImportOptions))
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.clearAllMocks(); vi.unstubAllGlobals() })

it('Import失敗のdialogに対象場面・停止理由・リトライ回数を表示する', async () => {
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'synthetic-failure', status: 'queued', task_type: 'import_document' })
  vi.mocked(streamTaskProgress).mockImplementation(async (_id, callbacks) => {
    callbacks.onError?.({
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_PROVIDER_TEXT', retryable: false,
      context: {
        reason: 'major_issues_after_revision', scene_number: 2,
        revision_count: 2, max_retries: 2, issue_types: ['source_contradiction'],
      },
    })
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider>
        <MemoryRouter initialEntries={['/analysis/new']}>
          <ImportSessionProvider><Routes><Route path="/analysis/new" element={<AnalysisPage />} /></Routes></ImportSessionProvider>
        </MemoryRouter>
      </VoiceLibraryProvider></LocaleProvider>
    </QueryClientProvider>,
  )
  await startImportFromDialog(new File(['合成小説'], 'synthetic.txt'))
  const dialog = await screen.findByRole('dialog')
  expect(dialog).toHaveTextContent('場面2')
  expect(dialog).toHaveTextContent('2/2回')
  expect(dialog).toHaveTextContent('重大な問題が残っています')
  expect(dialog).toHaveTextContent('原作の出来事との矛盾')
  expect(dialog).not.toHaveTextContent('PRIVATE_')
  expect(saveImportDraft).not.toHaveBeenCalled()
  client.clear()
})

it.each([false, true])('途中再生の選択とスクロールは原稿の再開位置に一致し、同一発話の受信で戻らない 置換=%s', async (replace) => {
  if (replace) vi.stubGlobal('narravantDesktop', {})
  DraftWebSocket.instances = []
  vi.stubGlobal('WebSocket', DraftWebSocket)
  const context = {
    state: 'running', currentTime: 0, sampleRate: 24000, destination: {},
    createBuffer: (_channels: number, length: number, sampleRate: number) => ({
      length, sampleRate, getChannelData: () => new Float32Array(length),
    }),
    createBufferSource: () => ({ buffer: null, connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn(), onended: null }),
    close: () => Promise.resolve(),
  }
  vi.stubGlobal('AudioContext', class { constructor() { return context } })
  const resumeSentence = 'Warning: The door is open.'
  const source = 'Title: Synthetic playback\nAuthor: Test author\n\nINT. ROOM - DAY #1#\n\n@ナレーター\n'
    + '前半の合成文です。'.repeat(40) + `\n${resumeSentence}\n\n@ナレーター\n次の発話です。`
  const edited = replace ? source.replaceAll('前半', '長くなった前半') : source
  const start = edited.indexOf(resumeSentence)
  const end = edited.indexOf('\n\n@ナレーター', start)
  const draft = {
    document_id: 'synthetic-scroll', version_id: 1, expected_version: null, title: '合成スクロール',
    source_fountain: source, scenes: [{ scene_number: 1, heading: 'INT. ROOM - DAY', text: '', dialogues: [] }],
    metadata: {}, analysis: { status: 'completed' as const, characters: [], turning_points: [] },
    narrator: { voice_traits: '落ち着いた声' },
    voice_assignments: [{ speaker: 'ナレーター', voice_id: 'voices/synthetic', voice_traits: '落ち着いた声' }],
    emotion_arc: { valence: [], tension: [], characters: {}, scene_mapping: [], valence_vector: [] },
  }
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'synthetic-import', status: 'queued', task_type: 'import_document' })
  vi.mocked(streamTaskProgress).mockImplementation(async (_id, callbacks) => {
    callbacks.onCompleted?.({ import_draft: draft })
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider>
        <MemoryRouter initialEntries={['/analysis/new']}>
          <ImportSessionProvider><Routes><Route path="/analysis/new" element={<AnalysisPage />} /></Routes></ImportSessionProvider>
        </MemoryRouter>
      </VoiceLibraryProvider></LocaleProvider>
    </QueryClientProvider>,
  )
  await startImportFromDialog(new File([source], 'synthetic.fountain'))
  fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
  const editor = await screen.findByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
  Object.defineProperty(editor, 'clientWidth', { value: 500 })
  const createRange = document.createRange.bind(document)
  vi.spyOn(document, 'createRange').mockImplementation(() => {
    const range = createRange()
    range.getBoundingClientRect = () => ({ top: 100 }) as DOMRect
    return range
  })
  if (replace) {
    fireEvent.click(screen.getByRole('button', { name: '検索・置換' }))
    const query = screen.getByRole('textbox', { name: '検索文字列' })
    fireEvent.change(query, { target: { value: '前半' } })
    fireEvent.change(screen.getByRole('textbox', { name: '置換文字列' }), { target: { value: '長くなった前半' } })
    fireEvent.click(screen.getByRole('button', { name: 'すべて置換' }))
    fireEvent.change(query, { target: { value: 'Warning' } })
    expect(editor.selectionStart).toBe(start)
  } else {
    editor.setSelectionRange(start + 2, start + 2)
    fireEvent.select(editor)
  }
  const append = vi.spyOn(document.body, 'append')
  fireEvent.click(screen.getByRole('button', { name: '再生開始' }))
  await waitFor(() => expect(DraftWebSocket.instances[0]?.sentMessages).toHaveLength(1))
  const scroll = vi.spyOn(scriptScroll, 'scrollTextRangeIntoView')
  const ws = DraftWebSocket.instances[0]
  fireEvent.keyDown(editor, { ctrlKey: true, key: 'z' })
  expect(editor).toHaveValue(edited)
  if (replace) expect(JSON.parse(ws.sentMessages[0]).draft.source_fountain).toBe(edited)
  expect(JSON.parse(ws.sentMessages[0])).toMatchObject({
    action: 'start', scene_number: 1, start_utterance_index: 1, start_source_offset: start,
  })
  ws.onmessage?.({ data: JSON.stringify({ event: 'utterance_start', speaker: 'ナレーター', scene_number: 1, utterance_index: 1 }) })
  ws.onmessage?.({ data: JSON.stringify({ event: 'audio_chunk', data: 'AAA=', buffer_id: 1 }) })
  await waitFor(() => expect([editor.selectionStart, editor.selectionEnd]).toEqual([start, end]))
  expect(editor.value.slice(editor.selectionStart, editor.selectionEnd)).toBe(resumeSentence)
  expect(scroll).toHaveBeenLastCalledWith(editor, edited, { start, end })
  expect(scroll).toHaveBeenCalledTimes(1)
  editor.scrollTop = 500
  context.currentTime = 1
  act(() => ws.onmessage?.({ data: JSON.stringify({ event: 'audio_chunk', data: 'AAA=', buffer_id: 2 }) }))
  await waitFor(() => expect(scroll).toHaveBeenCalledTimes(1))
  expect(editor.scrollTop).toBe(500)
  const rendersBeforeNextUtterance = renderTabs.mock.calls.length
  context.currentTime = 2
  act(() => {
    ws.onmessage?.({ data: JSON.stringify({ event: 'utterance_start', speaker: 'ナレーター', scene_number: 1, utterance_index: 2 }) })
    ws.onmessage?.({ data: JSON.stringify({ event: 'audio_chunk', data: 'AAA=', buffer_id: 3 }) })
  })
  await waitFor(() => expect(editor.selectionStart).toBe(edited.indexOf('次の発話')))
  expect(renderTabs).toHaveBeenCalledTimes(rendersBeforeNextUtterance)
  const mirrors = append.mock.calls.flat().filter((node): node is HTMLDivElement => node instanceof HTMLDivElement && node.style.left === '-100000px')
  expect(mirrors).toHaveLength(1)
  expect(mirrors[0].isConnected).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: '再生停止' }))
  await waitFor(() => expect(mirrors[0].isConnected).toBe(false))
  expect(editor.value).toBe(edited)
  expect(saveImportDraft).not.toHaveBeenCalled()
  expect(updateDocument).not.toHaveBeenCalled()
  client.clear()
})

it.each([
  { individualNarrator: false, savedDocument: false },
  { individualNarrator: true, savedDocument: false },
  { individualNarrator: true, savedDocument: true },
])('生成した最新の声で保存せず再生する: $individualNarrator / 保存済み作品: $savedDocument', async ({ individualNarrator, savedDocument }) => {
  DraftWebSocket.instances = []
  const user = userEvent.setup()
  vi.stubGlobal('WebSocket', DraftWebSocket)
  const draft = {
    document_id: 'unsaved-import', version_id: 1, expected_version: null, title: '合成サンプル',
    source_fountain: 'INT. ROOM - DAY #1#\n\n@ナレーター\n最初の場面。\n\nINT. GARDEN - DAY #2#\n\n@ナレーター\n次の場面。\n\n@Alice\n[[listener:Bob]]\nHello. |Good day|',
    source_language: 'ja' as const,
    scenes: [
      { scene_number: 1, heading: 'INT. ROOM - DAY', text: '', dialogues: [] },
      { scene_number: 2, heading: 'INT. GARDEN - DAY', text: '', dialogues: [] },
    ],
    metadata: {}, analysis: { status: 'completed' as const, characters: [{ name: 'Alice', voice_traits: '明るい声' }, { name: 'Bob', voice_traits: '低い声' }], turning_points: [] },
    narrator: { voice_traits: '落ち着いた声' }, voice_assignments: [],
    emotion_arc: { valence: [], tension: [], characters: {}, scene_mapping: [], valence_vector: [] },
  }
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'import-task', status: 'queued', task_type: 'import_document' })
  vi.mocked(streamTaskProgress).mockImplementation(async (_id, callbacks) => {
    callbacks.onCompleted?.({ import_draft: draft })
  })
  const assignment = { speaker: 'ナレーター', voice_id: 'voices/synthetic', voice_traits: '落ち着いた声' }
  const alice = { speaker: 'Alice', voice_id: 'voices/alice', voice_traits: '明るい声' }
  const bob = { speaker: 'Bob', voice_id: 'voices/bob', voice_traits: '低い声' }
  vi.mocked(createVoice).mockResolvedValueOnce(assignment).mockResolvedValueOnce(alice).mockResolvedValueOnce(bob)
  if (savedDocument) {
    vi.mocked(getDocument).mockResolvedValue({
      ...draft, is_saved: true, current_version_id: 1, expected_version: 1,
      owner_user_id: 'local', owner_email: 'local@example.test', shared_count: 0,
      created_at: '2026-10-15T00:00:00Z', updated_at: '2026-10-15T00:00:00Z',
      capabilities: { can_edit: true, can_delete: true, can_share: false },
    })
    vi.mocked(getVersions).mockResolvedValue({ items: [] })
  }
  const route = savedDocument ? `/analysis/${draft.document_id}` : '/analysis/new'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider>
        <MemoryRouter initialEntries={[route]}>
          <ImportSessionProvider><Routes><Route path="/analysis/new" element={<AnalysisPage />} /><Route path="/analysis/:documentId" element={<AnalysisPage />} /></Routes></ImportSessionProvider>
        </MemoryRouter>
      </VoiceLibraryProvider></LocaleProvider>
    </QueryClientProvider>,
  )
  if (!savedDocument) await startImportFromDialog(new File([draft.source_fountain], 'synthetic.fountain'))
  if (!savedDocument) fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
  const sceneInput = await screen.findByRole('spinbutton', { name: '再生開始シーン番号' })
  expect(sceneInput).toBeEnabled()
  expect(screen.getByRole('button', { name: '再生開始' })).toBeEnabled()
  fireEvent.change(sceneInput, { target: { value: '2' } })
  const editor = screen.getByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
  expect(editor.selectionStart).toBe(draft.source_fountain.indexOf('INT. GARDEN'))

  fireEvent.click(screen.getByRole('button', { name: '再生開始' }))
  expect(await screen.findByText('声が作成されていません')).toBeInTheDocument()
  expect(DraftWebSocket.instances).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: '閉じる' }))
  if (individualNarrator) {
    fireEvent.click(screen.getByRole('button', { name: 'ナレーターを開く' }))
    fireEvent.click(screen.getByRole('button', { name: 'ナレーターを編集' }))
    fireEvent.click(screen.getByRole('button', { name: 'ナレーター 生成' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'ナレーター 再生' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: 'OK' }))
  }
  await user.click(screen.getByRole('button', { name: '話者の操作メニュー' }))
  await user.click(screen.getByRole('menuitem', { name: '全話者の声を生成' }))
  await waitFor(() => expect(createVoice).toHaveBeenCalled())
  await user.click(within(await screen.findByRole('dialog', { name: '声の生成結果' })).getByRole('button', { name: '閉じる' }))
  await user.click(screen.getByRole('button', { name: '話者の操作メニュー' }))
  const generateAllItem = await screen.findByRole('menuitem', { name: '全話者の声を生成' })
  await waitFor(() => expect(generateAllItem).not.toHaveAttribute('aria-disabled', 'true'))
  await user.keyboard('{Escape}')
  const pronunciationDictionary = { schema_version: 1 as const, initialization: 'completed' as const, entries: [{
    id: '1250aa43-a1cb-47a3-a6e4-d2d83604f13c', surface: '場面', reading: 'ばめん',
    language_code: 'ja-JP' as const, reading_format: 'kana' as const, scope: { type: 'document' as const },
  }] }
  act(() => renderTabs.mock.lastCall?.[0].onDraftChange?.({ pronunciation_dictionary: pronunciationDictionary }))
  await waitFor(() => expect(renderTabs.mock.lastCall?.[0].document.pronunciation_dictionary).toEqual(pronunciationDictionary))
  fireEvent.click(screen.getByRole('button', { name: '再生開始' }))
  await waitFor(() => expect(DraftWebSocket.instances[0]?.sentMessages).toHaveLength(1))
  const ws = DraftWebSocket.instances[0]
  expect(ws.url).toMatch(/\/api\/v1\/documents\/playback$/)
  expect(JSON.parse(ws.sentMessages[0])).toEqual({
    action: 'start', scene_number: 2, start_utterance_index: 0,
    draft: { source_fountain: draft.source_fountain, source_language: 'ja', voice_assignments: [assignment, alice, bob], pronunciation_dictionary: pronunciationDictionary },
  })
  expect(createVoice).toHaveBeenCalledTimes(3)
  expect(vi.mocked(createVoice).mock.calls.map((call) => call[1].speaker)).toEqual(['ナレーター', 'Alice', 'Bob'])
  expect(screen.queryByText('声が作成されていません')).not.toBeInTheDocument()
  if (!savedDocument) {
    expect(getDocument).not.toHaveBeenCalled()
    expect(getVersions).not.toHaveBeenCalled()
  }
  expect(saveImportDraft).not.toHaveBeenCalled()
  expect(updateDocument).not.toHaveBeenCalled()
  client.clear()
})


it('発音辞書と本文記法を一組の未保存ドラフトへ反映する', async () => {
  const source = 'INT. ROOM - DAY #1#\n\n@ナレーター\n😀東海林さんと東海林さん。'
  const draft = {
    document_id: 'synthetic-dictionary-jump', version_id: 1, expected_version: null, title: '合成箇所選択',
    source_fountain: source, scenes: [{ scene_number: 1, heading: 'INT. ROOM - DAY', text: '', dialogues: [] }],
    metadata: {}, analysis: { status: 'completed' as const, characters: [], turning_points: [] },
    narrator: { voice_traits: '' }, voice_assignments: [],
    emotion_arc: { valence: [], tension: [], characters: {}, scene_mapping: [], valence_vector: [] },
  }
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'synthetic-import', status: 'queued', task_type: 'import_document' })
  vi.mocked(streamTaskProgress).mockImplementation(async (_id, callbacks) => { callbacks.onCompleted?.({ import_draft: draft }) })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider>
        <MemoryRouter initialEntries={['/analysis/new']}>
          <ImportSessionProvider><Routes><Route path="/analysis/new" element={<AnalysisPage />} /></Routes></ImportSessionProvider>
        </MemoryRouter>
      </VoiceLibraryProvider></LocaleProvider>
    </QueryClientProvider>,
  )
  await startImportFromDialog(new File([source], 'synthetic.fountain'))
  fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
  const editor = await screen.findByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
  const annotated = source.replace('東海林', '{{東海林|しょうじ}}')
  const dictionary = { schema_version: 1 as const, initialization: 'completed' as const, entries: [] }
  act(() => renderTabs.mock.lastCall?.[0].onDraftChange?.({ source_fountain: annotated, pronunciation_dictionary: dictionary }))
  await waitFor(() => expect(editor.value).toBe(annotated))
  expect(renderTabs.mock.lastCall?.[0].document.pronunciation_dictionary).toEqual(dictionary)
  expect(saveImportDraft).not.toHaveBeenCalled()
  client.clear()
})
