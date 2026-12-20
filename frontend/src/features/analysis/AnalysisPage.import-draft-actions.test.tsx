import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  deleteDocument,
  discardImportDraft,
  getDocument,
  getVersion,
  getVersions,
  getImportGenerationOptions,
  importDocument,
  reanalyzeImportDraftEmotionArc,
  saveImportDraft,
  shortenDocument,
  updateDocument,
} from '@/api/documents'
import { streamTaskProgress } from '@/api/tasks'
import type { TaskStreamCallbacks } from '@/api/tasks'
import type { DocumentDetail } from '@/api/contracts'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { AnalysisPage } from './AnalysisPage'
import { ImportSessionProvider } from './ImportSessionProvider'
import { VoiceLibraryProvider } from './VoiceLibraryProvider'

import { durationAssumptions, startImportFromDialog, testImportOptions } from './import-test-helpers'
vi.mock('@/api/documents', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/documents')>(),
  deleteDocument: vi.fn(), discardImportDraft: vi.fn(), getDocument: vi.fn(), getVersion: vi.fn(), getVersions: vi.fn(),
  getImportGenerationOptions: vi.fn(), importDocument: vi.fn(), reanalyzeImportDraftEmotionArc: vi.fn(), saveImportDraft: vi.fn(), shortenDocument: vi.fn(), updateDocument: vi.fn(),
}))
vi.mock('@/api/tasks', () => ({ streamTaskProgress: vi.fn(), cancelTask: vi.fn() }))
vi.mock('./DocumentList', async () => {
  const { useState } = await import('react')
  return {
    DocumentList: () => {
      const [sort, setSort] = useState<'none' | 'title:asc'>('none')
      return <div data-testid="document-list-sort" data-sort={sort}><button onClick={() => setSort('title:asc')} type="button">Mock sort</button></div>
    },
  }
})
vi.mock('./AnalysisTabsPanel', () => ({
  AnalysisTabsPanel: ({ onReanalyze, onSelectVersion }: { onReanalyze?: () => void; onSelectVersion: (version: number) => void }) => <>
    {onReanalyze && <button onClick={onReanalyze}>Open Emotional Arc reanalysis</button>}
    <button type="button" onClick={() => onSelectVersion(1)}>Open version 1</button>
  </>,
}))
vi.mock('@/components/NarravantHeader', () => ({
  NarravantHeader: ({ actions }: { actions: ReactNode }) => <TooltipProvider><header>{actions}</header></TooltipProvider>,
}))
vi.mock('./AnalysisContent', () => ({ AnalysisContent: () => null }))
vi.mock('./TaskProgressDialog', () => ({
  TaskProgressDialog: ({ onDismiss, task }: { onDismiss: () => void; task?: { terminal?: string } }) => task?.terminal
    ? <button onClick={onDismiss}>Dismiss task progress</button>
    : null,
}))
vi.mock('./AudiobookPlayer', () => ({ AudiobookPlayer: () => null }))
vi.mock('react-resizable-panels', () => ({
  Group: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Panel: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Separator: () => null,
}))

const savedDocument: DocumentDetail = {
  document_id: 'existing-document', owner_user_id: 'synthetic-owner', title: 'Saved source',
  current_version_id: 1, version_id: 1, expected_version: 1, is_saved: true,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
  owner_email: 'owner@example.test', shared_count: 0,
  capabilities: { can_delete: true, can_edit: true, can_share: false },
  source_fountain: 'Title: Saved source\n\nINT. SAVED ROOM - DAY #1#\n\nSaved body.',
  scenes: [{ scene_number: 1, heading: 'INT. SAVED ROOM - DAY', text: 'Saved body.', dialogues: [] }],
  metadata: { synopsis: 'Synthetic synopsis.', logline: 'Synthetic logline.', theme_setting: 'Synthetic theme.' }, narrator: { voice_traits: '' }, voice_assignments: [],
  emotion_arc: {
    valence: [4], tension: [0], characters: { ALICE: [4] },
    scene_mapping: [{ point_number: 1, start_scene_number: 1, end_scene_number: 1, representative_scene_number: 1 }],
    valence_vector: [0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
  },
  analysis: {
    status: 'completed', turning_points: [1, 2, 3, 4, 5].map((tp_number) => ({ tp_number, label: `TP${tp_number}`, availability: 'not_applicable', scene_number: null, change: null, involved_characters: [], reason: 'Synthetic absence.' })),
    characters: [{
      name: 'ALICE', external_goal: 'Synthetic goal', internal_need: 'Synthetic need',
      fear_or_cost: 'Synthetic risk', obstacle: 'Synthetic obstacle', choice: 'Synthetic choice',
      agency: 'Synthetic agency', goal_to_outcome: 'Synthetic outcome', related_turning_points: [], voice_traits: '',
    }],
  },
}

function importedDraft(documentId: string, title: string, sourceFountain: string) {
  return {
    document_id: documentId,
    version_id: 1,
    expected_version: null,
    title,
    source_fountain: sourceFountain,
    scenes: [{ scene_number: 1, heading: 'INT. IMPORTED ROOM - DAY', text: '', dialogues: [] }],
    metadata: { ...savedDocument.metadata },
    analysis: { ...savedDocument.analysis, characters: [...savedDocument.analysis.characters] },
    emotion_arc: { ...savedDocument.emotion_arc, characters: { ...savedDocument.emotion_arc.characters } },
    narrator: savedDocument.narrator,
    voice_assignments: [],
  }
}

function renderPage(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const rendered = render(
    <QueryClientProvider client={client}><TooltipProvider>
      <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}>
        <MemoryRouter initialEntries={[path]}>
          <VoiceLibraryProvider><ImportSessionProvider><Routes>
            <Route path="/analysis/new" element={<AnalysisPage />} />
            <Route path="/analysis/:documentId" element={<AnalysisPage />} />
          </Routes></ImportSessionProvider></VoiceLibraryProvider>
        </MemoryRouter>
      </LocaleProvider>
    </TooltipProvider></QueryClientProvider>,
  )
  return { ...rendered, client }
}

afterEach(() => { cleanup(); vi.clearAllMocks() })
beforeEach(() => {
  vi.mocked(getDocument).mockResolvedValue(savedDocument)
  vi.mocked(getVersions).mockResolvedValue({
    items: [{ version_id: 1, created_at: savedDocument.created_at, is_current: true }],
  })
  vi.mocked(discardImportDraft).mockResolvedValue(undefined)
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'import-task-1', task_type: 'document_import', status: 'queued' })
  vi.mocked(reanalyzeImportDraftEmotionArc).mockResolvedValue({ task_id: 'reanalyze-task', task_type: 'emotion_arc_reanalysis', status: 'queued' })
  vi.mocked(saveImportDraft).mockResolvedValue({ document_id: 'second-import', version_id: 1, expected_version: 1 })
})

beforeEach(() => vi.mocked(getImportGenerationOptions).mockResolvedValue(testImportOptions))

it('keeps desktop toolbar actions visible and opens the same dialogs as the native menu', async () => {
  const setDocumentMenu = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('narravantDesktop', { setDocumentMenu })
  const labels = ['短縮版を生成', '書き出し', '削除']
  try {
    const empty = renderPage('/analysis/new')
    for (const name of labels) expect(screen.getByRole('button', { name })).toBeDisabled()
    expect(setDocumentMenu).toHaveBeenLastCalledWith({ save: false, shorten: false, exportable: false, removable: false })
    empty.unmount()
    empty.client.clear()

    const active = renderPage('/analysis/existing-document')
    await screen.findByRole('textbox', { name: '脚本本文' })
    for (const name of labels) expect(screen.getByRole('button', { name })).toBeEnabled()
    expect(setDocumentMenu).toHaveBeenLastCalledWith({ save: false, shorten: true, exportable: true, removable: true })

    fireEvent.click(screen.getByRole('button', { name: '短縮版を生成' }))
    expect(await screen.findByRole('dialog', { name: '短縮版を生成' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'キャンセル' }))

    fireEvent.click(screen.getByRole('button', { name: '書き出し' }))
    expect(await screen.findByRole('dialog', { name: '書き出し' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '閉じる' }))

    fireEvent.click(screen.getByRole('button', { name: '削除' }))
    expect(await screen.findByRole('alertdialog', { name: '文書を削除しますか？' })).toBeVisible()
    expect(deleteDocument).not.toHaveBeenCalled()
    active.client.clear()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('exports a saved title change on the same version while retaining unsaved text', async () => {
  const exportDocument = vi.fn().mockResolvedValue('saved')
  vi.stubGlobal('narravantDesktop', { exportDocument })
  try {
    const { client } = renderPage('/analysis/existing-document')
    const editor = await screen.findByRole('textbox', { name: '脚本本文' })
    const draftText = savedDocument.source_fountain + '\nUnsaved synthetic sentence.'
    fireEvent.change(editor, { target: { value: draftText } })
    act(() => {
      client.setQueryData(['document', savedDocument.document_id], {
        ...savedDocument, title: 'Renamed title', expected_version: savedDocument.expected_version + 1,
      })
    })
    expect(editor).toHaveValue(draftText)
    fireEvent.click(screen.getByRole('button', { name: '書き出し' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Fountain（.fountain）' }))
    await waitFor(() => expect(exportDocument).toHaveBeenCalledExactlyOnceWith('Renamed_title.fountain', 'fountain', draftText))
    client.clear()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('keeps a newer rename when an earlier body save response arrives last', async () => {
  let finishSave!: (saved: DocumentDetail) => void
  vi.mocked(updateDocument).mockImplementationOnce(() => new Promise(resolve => { finishSave = resolve }))
  const { client } = renderPage('/analysis/existing-document')
  const editor = await screen.findByRole('textbox', { name: '脚本本文' })
  const draftText = savedDocument.source_fountain + '\nSaved synthetic sentence.'
  fireEvent.change(editor, { target: { value: draftText } })
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  await waitFor(() => expect(updateDocument).toHaveBeenCalledTimes(1))
  const earlierSave = {
    ...savedDocument, source_fountain: draftText, version_id: 2, current_version_id: 2, expected_version: 2,
  }
  const laterRename = { ...earlierSave, title: 'Renamed after save', expected_version: 3 }
  const key = ['document', savedDocument.document_id]
  await act(async () => {
    client.setQueryData(key, laterRename)
    finishSave(earlierSave)
  })
  expect(client.getQueryData(key)).toEqual(laterRename)
  expect(editor).toHaveValue(draftText)
  client.clear()
})

it('preserves an unsaved draft and its revision when a rename refresh brings a different content version', async () => {
  const { client } = renderPage('/analysis/existing-document')
  const editor = await screen.findByRole('textbox', { name: '脚本本文' })
  const draftText = savedDocument.source_fountain + '\nKeep this unsaved draft.'
  fireEvent.change(editor, { target: { value: draftText } })
  await act(async () => {
    client.setQueryData(['document', savedDocument.document_id], {
      ...savedDocument, title: 'Current saved title', expected_version: 3, current_version_id: 2, version_id: 2,
      source_fountain: 'Title: Current saved title\n\nINT. OTHER ROOM - DAY #1#\n\nNewer saved body.',
    })
  })
  expect(editor).toHaveValue(draftText)
  vi.mocked(updateDocument).mockRejectedValueOnce(Object.assign(new Error('Synthetic conflict'), { status: 409 }))
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  await waitFor(() => expect(updateDocument).toHaveBeenCalledWith(savedDocument.document_id, expect.objectContaining({
    expected_version: 1, base_version_id: 1, fountain_text: draftText,
  })))
  expect(editor).toHaveValue(draftText)
  client.clear()
})

it('does not advance the revision of a historical draft if its current version changes elsewhere', async () => {
  const historical = {
    ...savedDocument, current_version_id: 2, expected_version: 2,
    source_fountain: savedDocument.source_fountain + '\nHistorical synthetic sentence.',
  }
  vi.mocked(getDocument).mockResolvedValueOnce({ ...savedDocument, version_id: 2, current_version_id: 2, expected_version: 2 })
  vi.mocked(getVersion).mockResolvedValueOnce(historical)
  const { client } = renderPage('/analysis/existing-document')
  await screen.findByRole('textbox', { name: '脚本本文' })
  fireEvent.click(screen.getByRole('button', { name: 'Open version 1' }))
  await waitFor(() => expect(getVersion).toHaveBeenCalledWith(savedDocument.document_id, 1))
  const editor = await screen.findByRole('textbox', { name: '脚本本文' })
  await waitFor(() => expect(editor).toHaveValue(historical.source_fountain))
  const draftText = historical.source_fountain + '\nKeep this historical draft.'
  fireEvent.change(editor, { target: { value: draftText } })
  await act(async () => {
    client.setQueryData(['document', savedDocument.document_id, 'version', 1], {
      ...historical, current_version_id: 3, expected_version: 4,
    })
    // Wait for the query observer to deliver the refreshed history entry before saving.
    await new Promise<void>(resolve => setTimeout(resolve, 0))
  })
  vi.mocked(updateDocument).mockRejectedValueOnce(Object.assign(new Error('Synthetic conflict'), { status: 409 }))
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  await waitFor(() => expect(updateDocument).toHaveBeenCalledWith(savedDocument.document_id, expect.objectContaining({
    expected_version: 2, base_version_id: 1, fountain_text: draftText,
  })))
  client.clear()
})

describe('Import後、Save前の操作', () => {
  it('Import完了が表示中の未保存編集を上書きしない', async () => {
    let complete!: NonNullable<TaskStreamCallbacks['onCompleted']>
    vi.mocked(streamTaskProgress).mockImplementation((_id, callbacks) => new Promise<void>((resolve) => {
      complete = (event) => { callbacks.onCompleted?.(event); resolve() }
    }))
    const { client } = renderPage('/analysis/existing-document')
    await screen.findByRole('textbox', { name: '脚本本文' })
    await startImportFromDialog(new File(['synthetic input'], 'synthetic.fountain'))
    await waitFor(() => expect(complete).toBeTypeOf('function'))
    fireEvent.click(screen.getByRole('button', { name: '閉じる' }))
    const edited = savedDocument.source_fountain + '\n手元の合成編集。'
    fireEvent.change(screen.getByRole('textbox', { name: '脚本本文' }), { target: { value: edited } })
    await act(async () => { complete({ import_draft: importedDraft('pending', 'Pending', 'Title: Pending\n\nINT. ROOM - DAY #1#\n\nImported.') }) })
    expect(screen.getByRole('textbox', { name: '脚本本文' })).toHaveValue(edited)
    expect(saveImportDraft).not.toHaveBeenCalled()
    expect(updateDocument).not.toHaveBeenCalled()
    client.clear()
  })
  it('Native JSON draftではDeleteを無効にし、Saveを有効にする', async () => {
    const nativeDraft = importedDraft('native-unsaved', 'Native import', 'Title: Native import\n\nINT. IMPORTED ROOM - DAY #1#\n\nNative body.')
    vi.mocked(streamTaskProgress).mockImplementation(async (_taskId, callbacks) => {
      await callbacks.onCompleted?.({ import_draft: nativeDraft } as never)
    })
    const { client } = renderPage('/analysis/existing-document')

    await screen.findByRole('textbox', { name: '脚本本文' })
    await startImportFromDialog(new File(['synthetic native'], 'synthetic.native.json', { type: 'application/json' }))

    fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
    await waitFor(() => expect(screen.getByRole('textbox', { name: '脚本本文' })).toHaveValue(nativeDraft.source_fountain))
    expect(screen.getByRole('button', { name: '削除' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '保存' })).toBeEnabled()
    expect(deleteDocument).not.toHaveBeenCalled()
    client.clear()
  })

  it('Import draftを再Importでき、表示本文で再分析した結果をそのdraftのSaveに含める', async () => {
    const firstDraft = importedDraft('first-import', 'First import', 'Title: First\n\nINT. IMPORTED ROOM - DAY #1#\n\nFirst body.')
    const secondDraft = importedDraft('second-import', 'Second import', 'Title: Second\n\nINT. IMPORTED ROOM - DAY #1#\n\nSecond body.')
    const editedSource = 'Title: Second import\n\nINT. IMPORTED ROOM - DAY #1#\n\n@ALICE\nEdited visible body.'
    const updatedArc = {
      valence: [6], tension: [1], characters: { ALICE: [6] },
      scene_mapping: [{ point_number: 1, start_scene_number: 1, end_scene_number: 1, representative_scene_number: 1 }],
      valence_vector: [0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
    }
    vi.mocked(importDocument)
      .mockResolvedValueOnce({ task_id: 'import-task-1', task_type: 'document_import', status: 'queued' })
      .mockResolvedValueOnce({ task_id: 'import-task-2', task_type: 'document_import', status: 'queued' })
    vi.mocked(streamTaskProgress).mockImplementation(async (taskId, callbacks) => {
      if (taskId === 'import-task-1') await callbacks.onCompleted?.({ import_draft: firstDraft } as never)
      if (taskId === 'import-task-2') await callbacks.onCompleted?.({ import_draft: secondDraft } as never)
      if (taskId === 'reanalyze-task') await callbacks.onCompleted?.({
        document_id: 'second-import', version_id: 1, reanalysis: { emotion_arc: updatedArc },
      } as never)
    })
    const { client } = renderPage('/analysis/new')

    await startImportFromDialog(new File(['first synthetic'], 'first.fountain'))
    fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
    await waitFor(() => expect(screen.getByRole('textbox', { name: '脚本本文' })).toHaveValue(firstDraft.source_fountain))
    expect(screen.getByRole('button', { name: '文書の取り込み' })).toBeEnabled()

    await startImportFromDialog(new File(['second synthetic'], 'second.fountain'))
    fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
    fireEvent.click(await screen.findByRole('button', { name: '破棄して結果を開く' }))
    await waitFor(() => expect(screen.getByRole('textbox', { name: '脚本本文' })).toHaveValue(secondDraft.source_fountain))
    expect(discardImportDraft).toHaveBeenCalledWith('import-task-1')
    expect(importDocument).toHaveBeenCalledTimes(2)

    fireEvent.change(screen.getByRole('textbox', { name: '脚本本文' }), { target: { value: editedSource } })
    fireEvent.click(await screen.findByRole('button', { name: 'Open Emotional Arc reanalysis' }))
    fireEvent.click(screen.getByRole('button', { name: '再分析' }))
    await waitFor(() => expect(reanalyzeImportDraftEmotionArc).toHaveBeenCalledWith('import-task-2', editedSource))
    expect(saveImportDraft).not.toHaveBeenCalled()
    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss task progress' }))

    const createObjectURL = vi.fn((_blob: Blob) => 'blob:synthetic-export')
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL = createObjectURL
      static revokeObjectURL = vi.fn()
    })
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    fireEvent.click(screen.getByRole('button', { name: '書き出し' }))
    fireEvent.click(screen.getByRole('button', { name: /Native JSON/ }))
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    const exported = JSON.parse(await createObjectURL.mock.calls[0][0].text())
    expect(exported.document.source_fountain).toBe(editedSource)
    expect(exported.document.emotion_arc).toEqual({ valence: updatedArc.valence, tension: updatedArc.tension, characters: updatedArc.characters })
    anchorClick.mockRestore()
    vi.unstubAllGlobals()

    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    const titleInput = screen.getByRole('textbox', { name: 'ドキュメントのタイトル' })
    fireEvent.change(titleInput, { target: { value: 'Second import saved' } })
    fireEvent.click(screen.getAllByRole('button', { name: '保存' }).at(-1)!)

    await waitFor(() => expect(saveImportDraft).toHaveBeenCalledTimes(1))
    expect(saveImportDraft).toHaveBeenCalledWith('import-task-2', expect.objectContaining({
      title: 'Second import saved',
      fountain_text: editedSource,
      emotion_arc: updatedArc,
    }))
    expect(updateDocument).not.toHaveBeenCalled()
    client.clear()
  })

  it('保存済み文書の削除で文書一覧キャッシュを無効化し、一覧画面へ戻る', async () => {
    vi.mocked(deleteDocument).mockResolvedValue(undefined)
    const { client } = renderPage('/analysis/existing-document')

    await screen.findByRole('textbox', { name: '脚本本文' })
    fireEvent.click(screen.getByRole('button', { name: 'Mock sort' }))
    expect(screen.getByTestId('document-list-sort')).toHaveAttribute('data-sort', 'title:asc')
    client.setQueryData(['documents', '', undefined, undefined], {
      pages: [{ items: [], total: 1, limit: 20, offset: 0, sorts: [] }],
      pageParams: [0],
    })
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries')

    fireEvent.click(screen.getByRole('button', { name: '削除' }))
    await screen.findByText('文書を削除しますか？')
    fireEvent.click(screen.getAllByRole('button', { name: '削除' }).at(-1)!)

    await waitFor(() => expect(deleteDocument).toHaveBeenCalledWith('existing-document'))
    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['documents'] }))
    expect(client.getQueryState(['documents', '', undefined, undefined])?.isInvalidated).toBe(true)
    expect(client.getQueryData(['document', 'existing-document'])).toBeUndefined()
    expect(getDocument).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.queryByRole('textbox', { name: '脚本本文' })).not.toBeInTheDocument())
    expect(screen.getByTestId('document-list-sort')).toHaveAttribute('data-sort', 'title:asc')
    client.clear()
  })
})

it('keeps the unsaved source until the shortened result is opened and saves only the new draft', async () => {
  const source = importedDraft('original-draft', 'Original', 'Title: Original\n\n.灯台 #1#\n\n@ALICE\nThe box reads ١.')
  const shortened = {
    ...importedDraft('shortened-draft', 'Shortened', 'Title: Shortened\n\n灯台 #1#\n\n@ALICE\nThe box reads ١.'),
    generation_report: {
      operation: 'shorten', status: 'unavailable', limit_seconds: 180, estimated_seconds: null,
      profile_id: 'reading-v1', reason_codes: ['estimate_unavailable'], notes: [], assumptions: durationAssumptions,
    },
  }
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'source-task', task_type: 'document_import', status: 'queued' })
  vi.mocked(shortenDocument).mockResolvedValue({ task_id: 'short-task', task_type: 'document_shortening', status: 'queued' })
  vi.mocked(streamTaskProgress).mockImplementation(async (taskId, cb) => {
    cb.onCompleted?.({ import_draft: taskId === 'source-task' ? source : shortened } as never)
  })
  vi.mocked(discardImportDraft).mockResolvedValue(undefined)
  vi.mocked(saveImportDraft).mockResolvedValue({ document_id: 'shortened-draft', version_id: 1, expected_version: 1 })
  vi.mocked(getDocument).mockResolvedValue({
    ...savedDocument,
    ...importedDraft('shortened-draft', 'Shortened', shortened.source_fountain),
    expected_version: 1,
  })
  const { client } = renderPage('/analysis/new')

  await startImportFromDialog(new File(['synthetic'], 'original.fountain'))
  fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
  const editor = await screen.findByRole('textbox', { name: '脚本本文' })
  const edited = source.source_fountain + '\nAn unsaved edit.'
  fireEvent.change(editor, { target: { value: edited } })
  fireEvent.click(screen.getByRole('button', { name: '短縮版を生成' }))
  fireEvent.change(await screen.findByRole('textbox', { name: '目標時間（分）' }), { target: { value: '3' } })
  await waitFor(() => expect(screen.getByRole('button', { name: '生成' })).toBeEnabled())
  fireEvent.click(screen.getByRole('button', { name: '生成' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('再生時間を推定できません。')
  expect(screen.getByText('推定器で計算できない発話が脚本に含まれています。')).toBeVisible()
  expect(shortenDocument).toHaveBeenCalledWith(
    { sourceKey: 'source-task', title: 'Original', sourceFountain: edited },
    { targetDurationMinutes: 3, instructions: '' },
  )
  expect(editor).toHaveValue(edited)
  expect(discardImportDraft).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: '結果を開く' }))
  expect(await screen.findByText(/現在の未保存ドキュメントは破棄されます/)).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: '編集に戻る' }))
  expect(discardImportDraft).not.toHaveBeenCalled()
  expect(editor).toHaveValue(edited)
  fireEvent.click(screen.getByRole('button', { name: '短縮版を生成: 完了' }))
  fireEvent.click(await screen.findByRole('button', { name: '結果を開く' }))
  fireEvent.click(await screen.findByRole('button', { name: '破棄して結果を開く' }))
  await waitFor(() => expect(screen.getByRole('textbox', { name: '脚本本文' })).toHaveValue(shortened.source_fountain))
  expect(discardImportDraft).toHaveBeenCalledExactlyOnceWith('source-task')
  expect(saveImportDraft).not.toHaveBeenCalled()

  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(await screen.findByRole('textbox', { name: 'ドキュメントのタイトル' })).toHaveValue('Shortened')
  fireEvent.click(screen.getAllByRole('button', { name: '保存' }).at(-1)!)
  await waitFor(() => expect(saveImportDraft).toHaveBeenCalledTimes(1))
  expect(saveImportDraft).toHaveBeenCalledWith('short-task', expect.objectContaining({ title: 'Shortened' }))
  expect(vi.mocked(saveImportDraft).mock.calls[0][1]).not.toHaveProperty('generation_report')
  expect(updateDocument).not.toHaveBeenCalled()
  await waitFor(() => expect(getDocument).toHaveBeenCalledWith('shortened-draft'))
  const createObjectURL = vi.fn((_blob: Blob) => 'blob:shortened-export')
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = createObjectURL
    static revokeObjectURL = vi.fn()
  })
  const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
  try {
    fireEvent.click(await screen.findByRole('button', { name: '書き出し' }))
    const native = await screen.findByRole('button', { name: /Native JSON/ })
    expect(native).toBeEnabled()
    fireEvent.click(native)
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    const exported = await createObjectURL.mock.calls[0][0].text()
    expect(exported).toContain('١')
    expect(exported).not.toContain('generation_report')
  } finally {
    anchorClick.mockRestore()
    vi.unstubAllGlobals()
  }
  client.clear()
})

it.each(['web', 'desktop'])('%s の検索・置換は未保存本文の一致位置に移動し、保存した変更だけを開き直せる', async (platform) => {
  if (platform === 'desktop') vi.stubGlobal('narravantDesktop', {})
  try {
    const active = renderPage('/analysis/existing-document')
    const editor = await screen.findByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
    const text = savedDocument.source_fountain + '\n星🌟 test. 星🌟 test.'
    fireEvent.change(editor, { target: { value: text } })
    fireEvent.click(screen.getByRole('button', { name: '検索・置換' }))
    const query = screen.getByRole('textbox', { name: '検索文字列' })
    fireEvent.change(query, { target: { value: '存在しない' } })
    expect(screen.getByRole('button', { name: '置換' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'すべて置換' })).toBeDisabled()
    fireEvent.change(query, { target: { value: '星🌟' } })
    fireEvent.click(screen.getByRole('button', { name: '前の一致' }))
    expect(screen.getByText('2 / 2')).toBeVisible()
    expect(editor.selectionStart).toBe(text.lastIndexOf('星'))
    expect(editor).toHaveFocus()
    const replacement = screen.getByRole('textbox', { name: '置換文字列' })
    fireEvent.change(replacement, { target: { value: '明るい星空' } })
    fireEvent.click(screen.getByRole('button', { name: '置換' }))
    expect(editor).toHaveValue(text.slice(0, text.lastIndexOf('星')) + '明るい星空 test.')
    fireEvent.keyDown(editor, { ctrlKey: true, key: 'z' })
    expect(editor.selectionStart).toBe(text.lastIndexOf('星'))
    expect(await screen.findByText('2 / 2')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '次の一致' }))
    expect(editor.selectionStart).toBe(text.indexOf('星'))
    fireEvent.click(screen.getByRole('button', { name: '置換' }))
    expect(screen.getByText('1 / 1')).toBeVisible()
    expect(editor.selectionStart).toBe(editor.value.indexOf('星🌟'))
    fireEvent.change(query, { target: { value: 'test.' } })
    fireEvent.change(replacement, { target: { value: '$&!' } })
    fireEvent.click(screen.getByRole('button', { name: 'すべて置換' }))
    const expected = text.replace('星🌟', '明るい星空').split('test.').join('$&!')
    expect(editor).toHaveValue(expected)
    expect(editor).toHaveFocus()
    const afterAll = [editor.selectionStart, editor.selectionEnd]
    fireEvent.keyDown(editor, { ctrlKey: true, key: 'z' })
    const single = text.replace('星🌟', '明るい星空')
    expect(editor).toHaveValue(single)
    expect([editor.selectionStart, editor.selectionEnd]).toEqual([single.indexOf('test.'), single.indexOf('test.') + 5])
    fireEvent.keyDown(editor, { metaKey: true, key: 'z' })
    expect(editor).toHaveValue(text)
    expect([editor.selectionStart, editor.selectionEnd]).toEqual([text.indexOf('星'), text.indexOf('星') + 3])
    fireEvent.keyDown(editor, { ctrlKey: true, key: 'z' })
    expect(editor).toHaveValue(savedDocument.source_fountain)
    fireEvent.keyDown(editor, { ctrlKey: true, key: 'y' })
    fireEvent.keyDown(editor, { metaKey: true, shiftKey: true, key: 'Z' })
    fireEvent.keyDown(editor, { ctrlKey: true, shiftKey: true, key: 'z' })
    expect(editor).toHaveValue(expected)
    expect([editor.selectionStart, editor.selectionEnd]).toEqual(afterAll)
    expect(updateDocument).not.toHaveBeenCalled()
    const saved = { ...savedDocument, source_fountain: expected, version_id: 2, current_version_id: 2, expected_version: 2 }
    vi.mocked(updateDocument).mockResolvedValueOnce(saved)
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(updateDocument).toHaveBeenCalledWith(savedDocument.document_id, expect.objectContaining({ fountain_text: expected })))
    await waitFor(() => expect(screen.getByRole('button', { name: '保存' })).toBeDisabled())
    fireEvent.keyDown(editor, { ctrlKey: true, key: 'z' })
    expect(editor).toHaveValue(single)
    expect(updateDocument).toHaveBeenCalledTimes(1)
    active.unmount()
    active.client.clear()
    vi.mocked(getDocument).mockResolvedValueOnce(saved)
    const reopened = renderPage('/analysis/existing-document')
    const fresh = await screen.findByRole('textbox', { name: '脚本本文' })
    fireEvent.keyDown(fresh, { ctrlKey: true, key: 'z' })
    expect(fresh).toHaveValue(expected)
    reopened.client.clear()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('脚本の右クリックで切り取り・貼り付けを戻せる。権限エラーや遅れて届いた貼り付けは本文を壊さない', async () => {
  const readText = vi.fn<() => Promise<string>>().mockResolvedValue('星\r\n月')
  const writeText = vi.fn().mockRejectedValueOnce(new Error('denied')).mockResolvedValue(undefined)
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { readText, writeText } })
  const active = renderPage('/analysis/existing-document')
  try {
    const input = await screen.findByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
    const source = input.value
    const open = async () => {
      fireEvent.contextMenu(input)
      await screen.findByRole('menu')
    }
    const click = async (name: string) => {
      fireEvent.click(screen.getByRole('menuitem', { name }))
      await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    }
    act(() => { input.focus(); input.setSelectionRange(0, 5, 'backward') })
    await open()
    expect(screen.getByRole('menuitem', { name: '元に戻す' })).toHaveAttribute('aria-disabled', 'true')
    await click('切り取り')
    expect(writeText).toHaveBeenCalledWith('Title')
    expect(input).toHaveValue(source)
    await open()
    await click('切り取り')
    expect(input).toHaveValue(source.slice(5))
    await open()
    await click('貼り付け')
    expect(input).toHaveValue('星\n月' + source.slice(5))
    await open()
    await click('元に戻す')
    expect(input).toHaveValue(source.slice(5))
    fireEvent.keyDown(input, { ctrlKey: true, key: 'z' })
    expect(input).toHaveValue(source)
    expect([input.selectionStart, input.selectionEnd, input.selectionDirection]).toEqual([0, 5, 'backward'])
    let finishRead!: (text: string) => void
    readText.mockReturnValueOnce(new Promise(resolve => { finishRead = resolve }))
    await open()
    await click('貼り付け')
    fireEvent.change(input, { target: { value: source + 'new' } })
    await act(async () => finishRead('stale'))
    fireEvent.keyDown(input, { ctrlKey: true, key: 'y' })
    expect(input).toHaveValue(source + 'new')
  } finally {
    active.client.clear()
    if (original) Object.defineProperty(navigator, 'clipboard', original)
    else Reflect.deleteProperty(navigator, 'clipboard')
  }
})

it('デスクトップの編集メニューは脚本にフォーカスがある間だけ日本語の変換確定を一度に戻す', async () => {
  const setScriptHistory = vi.fn()
  const handlers = new Set<(action: 'undo' | 'redo') => void>()
  const command = (action: 'undo' | 'redo') => act(() => handlers.forEach(handler => handler(action)))
  vi.stubGlobal('narravantDesktop', {
    setScriptHistory,
    onMenuAction(handler: (action: 'undo' | 'redo') => void) {
      handlers.add(handler)
      return () => handlers.delete(handler)
    },
  })
  const active = renderPage('/analysis/existing-document')
  try {
    const input = await screen.findByRole('textbox', { name: '脚本本文' }) as HTMLTextAreaElement
    const source = input.value
    act(() => { input.focus(); input.setSelectionRange(0, 0) })
    fireEvent.compositionStart(input)
    fireEvent.change(input, { target: { value: 'ほし' + source } })
    fireEvent.keyDown(input, { ctrlKey: true, key: 'z', isComposing: true })
    expect(input).toHaveValue('ほし' + source)
    fireEvent.change(input, { target: { value: '星' + source, selectionStart: 1, selectionEnd: 1 } })
    fireEvent.compositionEnd(input)
    expect(setScriptHistory).toHaveBeenLastCalledWith({ undo: true, redo: false })
    command('undo')
    expect(input).toHaveValue(source)
    expect(input.selectionStart).toBe(0)
    expect(setScriptHistory).toHaveBeenLastCalledWith({ undo: false, redo: true })
    command('redo')
    expect(input).toHaveValue('星' + source)
    expect(input.selectionStart).toBe(1)
    fireEvent.keyDown(input, { ctrlKey: true, key: 'f' })
    expect(screen.getByRole('textbox', { name: '検索文字列' })).toHaveFocus()
    expect(setScriptHistory).toHaveBeenLastCalledWith(null)
    command('undo')
    expect(input).toHaveValue('星' + source)
  } finally {
    active.unmount()
    active.client.clear()
    vi.unstubAllGlobals()
  }
})
