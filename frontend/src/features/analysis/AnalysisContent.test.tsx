import { NarravantHeader } from '@/components/NarravantHeader'
import { VoiceLibraryProvider } from '@/features/analysis/VoiceLibraryProvider'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiClientError } from '@/api/client'
import type { DocumentDetail } from '@/api/contracts'
import { VOICE_LIMIT_EXCEEDED, type VoiceSummary } from '@/api/voices'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { AnalysisContent, type AnalysisDraftUpdate } from './AnalysisContent'

// 待機の実時間だけ短縮し、APIは全てFakeで検証する。
vi.mock('@/config/narravant', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/config/narravant')>(),
  VOICE_BATCH_RETRY_BACKOFF_MS: 5,
}))

// Mock the voices API so tests never call the real (billable) endpoints.
vi.mock('@/api/voices', async () => {
  const actual = await vi.importActual<typeof import('@/api/voices')>('@/api/voices')
  return {
    ...actual,
    createVoice: vi.fn(),
    deleteVoice: vi.fn(),
    getVoice: vi.fn(),
    listVoiceRegistryLabels: vi.fn(),
    getVoiceUsages: vi.fn(),
    listVoices: vi.fn(),
    previewVoice: vi.fn(),
  }
})

// Mock the PCM playback helper so no AudioContext is needed.
vi.mock('./audio-decoder', async () => {
  const actual = await vi.importActual<typeof import('./audio-decoder')>('./audio-decoder')
  return { ...actual, playPcm16: vi.fn().mockResolvedValue(undefined) }
})

import { createVoice, deleteVoice, getVoice, getVoiceUsages, listVoiceRegistryLabels, listVoices, previewVoice } from '@/api/voices'
import { playPcm16 } from './audio-decoder'

const FOUNTAIN = [
  'INT. ROOM - DAY',
  '',
  '@Alice',
  '（決意を込めて）',
  '',
  'I will save this town.',
].join('\n')

const mockDocument: DocumentDetail = {
  document_id: 'doc-test-1',
  owner_user_id: 'user-1',
  title: 'Test Script',
  current_version_id: 1,
  version_id: 1,
  expected_version: 1,
  is_saved: true,
  created_at: '2026-09-14T00:00:00Z',
  updated_at: '2026-09-14T00:00:00Z',
  owner_email: 'test@example.com',
  shared_count: 0,
  capabilities: {
    can_delete: false,
    can_edit: true,
    can_share: false,
  },
  source_fountain: FOUNTAIN,
  source_language: 'ja',
  scenes: [
    {
      scene_number: 1,
      heading: 'INT. ROOM - DAY',
      text: 'Alice walks in.',
      dialogues: [],
    },
  ],
  metadata: {
    synopsis: 'A test synopsis.',
    theme_setting: 'A test theme.',
  },
  narrator: { voice_traits: '知的な語り手' },
  voice_assignments: [],
  emotion_arc: {
    valence: [4],
    tension: [0],
    characters: {},
    scene_mapping: [{ point_number: 1, start_scene_number: 1, end_scene_number: 1, representative_scene_number: 1 }],
    valence_vector: [0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
  },
  analysis: {
    status: 'completed',
    characters: [
      {
        name: 'Alice',
        voice_traits: '勇敢な少女声',
        external_goal: 'Save town',
        internal_need: 'Courage',
        fear_or_cost: 'Death',
        obstacle: 'Monster',
        choice: 'Fight',
        agency: 'High',
        goal_to_outcome: 'Town saved',
        related_turning_points: [1],
      },
    ],
    turning_points: [],
  },
}

function documentWithVoice(): DocumentDetail {
  return {
    ...mockDocument,
    voice_assignments: [{ speaker: 'Alice', voice_id: 'voice_abc', voice_traits: '勇敢な少女声' }],
  }
}

function availableVoice(voice_id: string): VoiceSummary {
  return {
    voice_id,
    speaker_label: 'Synthetic speaker',
    voice_traits: 'Synthetic traits',
    language_code: 'ja-JP',
    created_at: null,
    created_at_source: 'unknown',
    expire_time: null,
    availability: 'available',
    expiry_state: 'unknown',
    last_checked_at: null,
    usage_count: null,
  }
}

afterEach(() => { cleanup(); delete window.narravantDesktop })
beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(createVoice).mockReset()
  vi.mocked(deleteVoice).mockReset().mockResolvedValue(undefined)
  vi.mocked(listVoices).mockReset().mockResolvedValue({ voices: [availableVoice('voice_abc')], complete: true, checked_at: null })
  vi.mocked(getVoice).mockReset().mockImplementation(async (voiceId) => availableVoice(voiceId))
})

function renderContent(document: DocumentDetail = mockDocument, onDraftChange?: (update: AnalysisDraftUpdate) => void, isDraft = false, locale: 'ja' | 'en' = 'ja') {
  return render(
    <LocaleProvider runtime={createLocaleRuntime({ initialLocale: locale })}><VoiceLibraryProvider>
      <NarravantHeader /><AnalysisContent isDraft={isDraft} document={document} onDraftChange={onDraftChange ?? (() => undefined)} titleMode="editable" />
    </VoiceLibraryProvider></LocaleProvider>,
  )
}

async function getVoiceActionMenuItem(user: ReturnType<typeof userEvent.setup>, label: string) {
  const existingItem = screen.queryByRole('menuitem', { name: label })
  if (existingItem) return existingItem
  await user.click(screen.getByRole('button', { name: /話者の操作メニュー|Character actions/ }))
  return screen.findByRole('menuitem', { name: label })
}

async function clickVoiceActionMenuItem(user: ReturnType<typeof userEvent.setup>, label: string) {
  await user.click(await getVoiceActionMenuItem(user, label))
}

describe('AnalysisContent 登場人物セクション', () => {
  it('テーマや文書タイトルヘッダーを表示せず、登場人物見出しを出す', () => {
    renderContent()
    expect(screen.queryByText('テーマ')).not.toBeInTheDocument()
    expect(screen.queryByText('A test theme.')).not.toBeInTheDocument()
    expect(screen.getByText('登場人物')).toBeInTheDocument()
    expect(screen.queryByText(/追加したキャラクターの Emotional arc/)).not.toBeInTheDocument()
  })

  it('登場人物の三点メニューに声の一覧・キャラクター追加・一括生成をまとめる', async () => {
    const user = userEvent.setup()
    renderContent()

    expect(screen.getByRole('button', { name: /話者の操作メニュー|Character actions/ })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /話者の操作メニュー|Character actions/ }))
    expect(screen.queryByRole('menuitem', { name: 'Manage Voices' })).not.toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'キャラクターを追加' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: '全話者の声を生成' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '全話者の声を生成' })).not.toBeInTheDocument()
  })

  it('登場人物見出しと一括生成は右ペインの先頭に固定する', () => {
    renderContent()

    expect(screen.getByRole('heading', { name: '登場人物' }).closest('.sticky')).toHaveClass('sticky', 'top-0')
  })

  it('全話者の声を生成中は現在の話者と進行数を表示する', async () => {
    let completeNarrator: ((value: { speaker: string; voice_id: string; voice_traits: string }) => void) | undefined
    vi.mocked(createVoice).mockImplementationOnce(() => new Promise((resolve) => { completeNarrator = resolve }))
    vi.mocked(createVoice).mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice-alice', voice_traits: '勇敢な少女声' })
    const user = userEvent.setup()
    renderContent({ ...mockDocument, narrator: { voice_traits: '知的な語り手', voice_cast: '落ち着いた男性' },
      analysis: { ...mockDocument.analysis, characters: [{ ...mockDocument.analysis.characters[0], voice_cast: '快活な少女' }] } })

    await clickVoiceActionMenuItem(user, '全話者の声を生成')

    expect(await screen.findByRole('status')).toHaveTextContent('ナレーターの声を生成中（1/2）')
    completeNarrator?.({ speaker: 'ナレーター', voice_id: 'voice-narrator', voice_traits: '知的な語り手' })
    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(2))
    expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'ナレーター', voice_traits: '知的な語り手', voice_cast: '落ち着いた男性' })
    expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'Alice', voice_traits: '勇敢な少女声', voice_cast: '快活な少女' })
  })

  it('全話者の声を生成は割当済みの声を再生成しない', async () => {
    vi.mocked(createVoice).mockResolvedValueOnce({ speaker: 'ナレーター', voice_id: 'voice-narrator', voice_traits: '知的な語り手' })
    const user = userEvent.setup()
    renderContent(documentWithVoice())

    const generateButton = await getVoiceActionMenuItem(user, '全話者の声を生成')
    await waitFor(() => expect(generateButton).not.toHaveAttribute('aria-disabled', 'true'))
    await user.click(generateButton)

    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(1))
    expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'ナレーター', voice_traits: '知的な語り手' })
    expect(createVoice).not.toHaveBeenCalledWith('doc-test-1', { speaker: 'Alice', voice_traits: '勇敢な少女声' })
  })

  it('既存割当の状態を初期確認し、失効していれば明示操作の生成対象にする', async () => {
    let resolveVoice: ((voice: VoiceSummary) => void) | undefined
    vi.mocked(listVoices).mockImplementationOnce(() => new Promise((resolve) => {
      resolveVoice = voice => resolve({ voices: [voice], checked_at: null, complete: true })
    }))
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'ナレーター', voice_id: 'voice-narrator', voice_traits: '知的な語り手' })
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice-alice', voice_traits: '勇敢な少女声' })
    const user = userEvent.setup()
    renderContent(documentWithVoice())

    const generateButton = await getVoiceActionMenuItem(user, '全話者の声を生成')
    expect(generateButton).toHaveAttribute('aria-disabled', 'true')
    resolveVoice?.({
      ...availableVoice('voice_abc'),
      expire_time: '2000-01-01T00:00:00+00:00',
      expiry_state: 'expired',
    })
    await waitFor(() => expect(generateButton).not.toHaveAttribute('aria-disabled', 'true'))
    expect(getVoice).not.toHaveBeenCalled()
    await user.click(generateButton)

    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(2))
    expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'Alice', voice_traits: '勇敢な少女声' })
  })

  it('既存割当を確認できないときは一括生成を止め、再確認を案内する', async () => {
    vi.mocked(listVoices).mockRejectedValueOnce(new Error('provider unavailable'))
    const user = userEvent.setup()
    renderContent(documentWithVoice())

    const generateButton = await getVoiceActionMenuItem(user, '全話者の声を生成')
    expect(getVoice).not.toHaveBeenCalled()
    expect(generateButton).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByText('割当済みの声を確認できませんでした。作成済みの声の一覧を開いて、状態を再確認してください。')).toBeInTheDocument()
  })

  it('一覧が不完全な間は未確認の割当を置き換えず、完全な一覧で再確認できる', async () => {
    vi.mocked(listVoices).mockResolvedValueOnce({ voices: [], checked_at: null, complete: false })
    const user = userEvent.setup()
    renderContent(documentWithVoice())
    expect(await getVoiceActionMenuItem(user, '全話者の声を生成')).toHaveAttribute('aria-disabled', 'true')
    expect(getVoice).not.toHaveBeenCalled()
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: '声を管理' }))
    await user.click(await screen.findByRole('button', { name: '閉じる' }))
    expect(await getVoiceActionMenuItem(user, '全話者の声を生成')).not.toHaveAttribute('aria-disabled', 'true')
  })

  it('管理画面で確認した欠落を、遅れて届く起動時の一覧で上書きしない', async () => {
    let resolveList: ((result: Awaited<ReturnType<typeof listVoices>>) => void) | undefined
    vi.mocked(listVoices).mockImplementationOnce(() => new Promise((resolve) => { resolveList = resolve }))
      .mockResolvedValue({ voices: [], checked_at: null, complete: true })
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'ナレーター', voice_id: 'voice-narrator', voice_traits: '知的な語り手' })
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice-alice', voice_traits: '勇敢な少女声' })
    const user = userEvent.setup()
    renderContent(documentWithVoice())

    await getVoiceActionMenuItem(user, '全話者の声を生成')
    await user.keyboard('{Escape}'); await user.click(screen.getByRole('button', { name: '声を管理' }))
    await waitFor(() => expect(listVoices).toHaveBeenCalledTimes(2))
    await user.click(screen.getByRole('button', { name: '閉じる' }))
    const generateButton = await getVoiceActionMenuItem(user, '全話者の声を生成')
    await waitFor(() => expect(generateButton).not.toHaveAttribute('aria-disabled', 'true'))
    await act(async () => {
      resolveList?.({
        voices: [{ ...availableVoice('voice_abc'), last_checked_at: '2026-10-15T10:00:01+00:00' }],
        checked_at: '2026-10-15T10:00:01+00:00',
        complete: true,
      })
    })

    await user.click(generateButton)
    await waitFor(() => expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'Alice', voice_traits: '勇敢な少女声' }))
  })

  it('脚本で発話しない分析上の人物は一括生成と再生前チェックの対象にしない', async () => {
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'ナレーター', voice_id: 'voice-narrator', voice_traits: '知的な語り手' })
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice-alice', voice_traits: '勇敢な少女声' })
    const user = userEvent.setup()
    renderContent({
      ...mockDocument,
      analysis: {
        ...mockDocument.analysis,
        characters: [
          ...mockDocument.analysis.characters,
          { ...mockDocument.analysis.characters[0], name: '言及だけの人物', voice_traits: '静かな声' },
        ],
      },
    })

    await clickVoiceActionMenuItem(user, '全話者の声を生成')

    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(2))
    expect(createVoice).not.toHaveBeenCalledWith('doc-test-1', { speaker: '言及だけの人物', voice_traits: '静かな声' })
  })

  it('閉じた人物欄は詳細項目を組み立てず、開いた時に最新の内容を表示する', async () => {
    let detailReads = 0
    const character = {
      ...mockDocument.analysis.characters[0],
      get external_goal() { detailReads++; return '合成の最新目標' },
    }
    const user = userEvent.setup()
    renderContent({ ...mockDocument, analysis: { ...mockDocument.analysis, characters: [character] } })
    expect(detailReads).toBe(0)
    await user.click(screen.getByLabelText('Aliceを開く'))
    expect(screen.getByText('合成の最新目標')).toBeInTheDocument()
    expect(detailReads).toBeGreaterThan(0)
  })

  it('開いた人物欄は再生中の表示専用への切替を反映する', async () => {
    const user = userEvent.setup()
    const runtime = createLocaleRuntime({ initialLocale: 'ja' })
    const onDraftChange = vi.fn()
    const tree = (titleMode: 'editable' | 'readonly') => <LocaleProvider runtime={runtime}><VoiceLibraryProvider><AnalysisContent document={mockDocument} onDraftChange={onDraftChange} titleMode={titleMode} /></VoiceLibraryProvider></LocaleProvider>
    const view = render(tree('editable'))
    await user.click(screen.getByLabelText('Aliceを開く'))
    expect(screen.getByLabelText('Aliceを編集')).toBeInTheDocument()
    view.rerender(tree('readonly'))
    expect(screen.queryByLabelText('Aliceを編集')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Aliceを表示')).toBeInTheDocument()
    await user.click(screen.getByLabelText('Aliceを表示'))
    expect(within(screen.getByRole('dialog')).getByLabelText('名前')).toBeDisabled()
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('キャラクター詳細を展開すると voice_traits の行を表示する', async () => {
    const user = userEvent.setup()
    renderContent()

    await user.click(screen.getByLabelText('Aliceを開く'))

    expect(screen.getByText('勇敢な少女声')).toBeInTheDocument()
  })

  it('ナレーターを割り当て可能な話者として表示し、voice_traits を出す', async () => {
    const user = userEvent.setup()
    renderContent()

    const narratorToggle = screen.getByLabelText('ナレーターを開く')
    expect(narratorToggle).toBeInTheDocument()

    await user.click(narratorToggle)
    expect(screen.getByText('知的な語り手')).toBeInTheDocument()
  })

  it('分析に含まれないが脚本で発話する話者も表示する', async () => {
    const user = userEvent.setup()
    const onDraftChange = vi.fn()
    renderContent({
      ...mockDocument,
      source_fountain: `${FOUNTAIN}\n\n@専門の猟師\nここは危険だ。`,
    }, onDraftChange)

    expect(screen.getByText('専門の猟師')).toBeInTheDocument()
    await user.click(screen.getByLabelText('専門の猟師を開く'))
    expect(screen.queryByText('自然な話し方の声')).not.toBeInTheDocument()
    expect(screen.queryByText('外的目標')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Add to Characters' }))
    expect(onDraftChange).toHaveBeenCalledWith(expect.objectContaining({
      analysis: expect.objectContaining({ characters: expect.arrayContaining([expect.objectContaining({ name: '専門の猟師' })]) }),
      emotion_arc: expect.objectContaining({ characters: expect.objectContaining({ '専門の猟師': [0] }) }),
    }))
  })

  it('キャラクター追加は人物と arc のキーだけを draft に加える', async () => {
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    const turningPoints = [{
      availability: 'identified' as const,
      tp_number: 1,
      label: '機会',
      scene_number: 1,
      change: '関係の変化',
      involved_characters: [{ name: '履歴人物', goal: '望み', conflict: '対立', choice: '選択', action: '行動', change: '変化' }],
    }]
    const document = {
      ...mockDocument,
      analysis: { ...mockDocument.analysis, turning_points: turningPoints },
    }
    renderContent(document, onDraftChange)

    await clickVoiceActionMenuItem(user, 'キャラクターを追加')
    await user.type(screen.getByRole('textbox', { name: 'キャラクター名' }), 'New Character')
    await user.click(screen.getByRole('button', { name: '追加' }))

    const update = onDraftChange.mock.calls[0][0]
    expect(update.analysis.characters.map((character: { name: string }) => character.name)).toEqual(['Alice', 'New Character'])
    expect(update.emotion_arc.characters).toEqual({ 'New Character': [0] })
    expect(update.analysis.turning_points).toEqual(turningPoints)
    expect(screen.queryByText(/追加したキャラクターの Emotional arc/)).not.toBeInTheDocument()
  })

  it('空名・重複名の追加と改名を受け付けない', async () => {
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    const document: DocumentDetail = {
      ...mockDocument,
      analysis: {
        ...mockDocument.analysis,
        characters: [
          ...mockDocument.analysis.characters,
          { ...mockDocument.analysis.characters[0], name: 'Bob' },
        ],
      },
      emotion_arc: { ...mockDocument.emotion_arc, characters: { Alice: [4], Bob: [2] } },
    }
    renderContent(document, onDraftChange)

    await clickVoiceActionMenuItem(user, 'キャラクターを追加')
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: '追加' }))
    expect(screen.getByRole('alert')).toBeInTheDocument()
    await user.type(screen.getByRole('textbox', { name: 'キャラクター名' }), 'Bob')
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: '追加' }))
    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'キャンセル' }))

    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    const editor = screen.getByRole('dialog')
    const name = within(editor).getByRole('textbox', { name: 'キャラクター名' })
    await user.clear(name)
    await user.click(within(editor).getByRole('button', { name: 'OK' }))
    expect(within(editor).getByRole('alert')).toBeInTheDocument()
    await user.type(name, 'Bob')
    await user.click(within(editor).getByRole('button', { name: 'OK' }))
    expect(within(editor).getByRole('alert')).toBeInTheDocument()
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('改名は arc の既存値を移し、転換点を変えない', async () => {
    const onDraftChange = vi.fn()
    const turningPoints = [{
      availability: 'identified' as const,
      tp_number: 1,
      label: '機会',
      scene_number: 1,
      change: '関係の変化',
      involved_characters: [{ name: 'Alice', goal: '望み', conflict: '対立', choice: '選択', action: '行動', change: '変化' }],
    }]
    const document: DocumentDetail = {
      ...mockDocument,
      analysis: { ...mockDocument.analysis, turning_points: turningPoints },
      emotion_arc: { ...mockDocument.emotion_arc, characters: { Alice: [5] } },
    }
    const user = userEvent.setup()
    renderContent(document, onDraftChange)
    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    const dialog = screen.getByRole('dialog')
    await user.clear(within(dialog).getByRole('textbox', { name: 'キャラクター名' }))
    await user.type(within(dialog).getByRole('textbox', { name: 'キャラクター名' }), 'Renamed Alice')
    await user.click(within(dialog).getByRole('button', { name: 'OK' }))

    const update = onDraftChange.mock.calls[0][0]
    expect(update.analysis.characters.map((character: { name: string }) => character.name)).toContain('Renamed Alice')
    expect(update.emotion_arc.characters).toEqual({ 'Renamed Alice': [5] })
    expect(update.analysis.turning_points).toEqual(turningPoints)
  })

  it('キャラクター削除は同名のプロフィールと arc キーだけを draft から除く', async () => {
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    const turningPoints = [{
      availability: 'identified' as const,
      tp_number: 1,
      label: '機会',
      scene_number: 1,
      change: '関係の変化',
      involved_characters: [{ name: 'Alice', goal: '望み', conflict: '対立', choice: '選択', action: '行動', change: '変化' }],
    }]
    const document: DocumentDetail = {
      ...mockDocument,
      analysis: { ...mockDocument.analysis, turning_points: turningPoints, characters: [...mockDocument.analysis.characters, { ...mockDocument.analysis.characters[0], name: 'Bob' }] },
      emotion_arc: { ...mockDocument.emotion_arc, characters: { Alice: [4], Bob: [0] } },
    }
    renderContent(document, onDraftChange)

    await user.click(screen.getByRole('button', { name: 'Bob を Characters から削除' }))
    await user.click(screen.getByRole('button', { name: '削除' }))

    const update = onDraftChange.mock.calls[0][0]
    expect(update.analysis.characters.map((character: { name: string }) => character.name)).toEqual(['Alice'])
    expect(update.emotion_arc.characters).toEqual({ Alice: [4] })
    expect(update.analysis.turning_points).toEqual(turningPoints)
  })
})

describe('AnalysisContent 編集ダイアログの声コントロール', () => {
  async function openCharacterDialog(document: DocumentDetail = mockDocument) {
    const user = userEvent.setup()
    renderContent(document)
    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    return { user, dialog: screen.getByRole('dialog') }
  }

  it('特徴は常時表示（Textarea）で、他フィールドは閉じている', async () => {
    const { dialog } = await openCharacterDialog()
    expect(within(dialog).getByLabelText('Alice 特徴')).toBeInTheDocument()
    expect(within(dialog).queryByLabelText('Alice 外的目標')).not.toBeInTheDocument()
    expect(within(dialog).queryByLabelText('Alice 内的欲求')).not.toBeInTheDocument()
  })

  it('チェック用文章は演技指示でなく最初のセリフを編集可能に表示し、声がなければ再生は無効', async () => {
    const { dialog } = await openCharacterDialog()
    const checkText = within(dialog).getByRole('textbox', { name: 'Alice チェック用文章' })
    expect(checkText).toHaveValue('I will save this town.')
    expect(within(dialog).getByRole('button', { name: 'Alice 再生' })).toBeDisabled()
    expect(within(dialog).getByRole('button', { name: 'Alice 生成' })).toBeEnabled()
  })

  it('声が既にあれば再生は有効で、previewVoice と再生を呼ぶ', async () => {
    vi.mocked(previewVoice).mockResolvedValue(new Uint8Array([1, 2, 3, 4]))
    const { user, dialog } = await openCharacterDialog(documentWithVoice())
    const playButton = within(dialog).getByRole('button', { name: 'Alice 再生' })
    expect(playButton).toBeEnabled()

    await user.click(playButton)

    await waitFor(() => expect(previewVoice).toHaveBeenCalledWith('doc-test-1', { voice_id: 'voice_abc', text: 'I will save this town.' }, fetch, false, expect.any(AbortSignal)))
    await waitFor(() => expect(playPcm16).toHaveBeenCalled())
  })

  it('編集したチェック用文章で試聴する', async () => {
    vi.mocked(previewVoice).mockResolvedValue(new Uint8Array([1, 2, 3, 4]))
    const { user, dialog } = await openCharacterDialog(documentWithVoice())
    const checkText = within(dialog).getByRole('textbox', { name: 'Alice チェック用文章' })

    await user.clear(checkText)
    await user.type(checkText, 'Custom line.')
    await user.click(within(dialog).getByRole('button', { name: 'Alice 再生' }))

    await waitFor(() => expect(previewVoice).toHaveBeenCalledWith('doc-test-1', { voice_id: 'voice_abc', text: 'Custom line.' }, fetch, false, expect.any(AbortSignal)))
  })

  it('生成した声はOKで初めて下書きへ反映する', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice-new', voice_traits: '勇敢な少女声' })
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    renderContent({ ...mockDocument, analysis: { ...mockDocument.analysis,
      characters: [{ ...mockDocument.analysis.characters[0], voice_cast: '快活な少女' }] } }, onDraftChange)
    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    const dialog = screen.getByRole('dialog')

    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))

    await waitFor(() => expect(createVoice).toHaveBeenCalledWith('doc-test-1', { speaker: 'Alice', voice_traits: '勇敢な少女声', voice_cast: '快活な少女' }))
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'OK' }))
    await waitFor(() => expect(onDraftChange).toHaveBeenCalledWith(expect.objectContaining({ voice_assignments: [{ speaker: 'Alice', voice_id: 'voice-new', voice_traits: '勇敢な少女声' }] })))
  })

  it('個別の声生成中は対象話者を表示する', async () => {
    let complete: ((value: { speaker: string; voice_id: string; voice_traits: string }) => void) | undefined
    vi.mocked(createVoice).mockImplementationOnce(() => new Promise((resolve) => { complete = resolve }))
    const { user, dialog } = await openCharacterDialog()

    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))

    expect(await within(dialog).findByRole('status')).toHaveTextContent('Aliceの声を生成中…')
    complete?.({ speaker: 'Alice', voice_id: 'voice-new', voice_traits: '勇敢な少女声' })
    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(1))
  })
})

describe('AnalysisContent 声の上限エラー', () => {
  it('一括の上限エラーも各話者を再試行して最後の結果から一覧へ移る', async () => {
    vi.mocked(createVoice).mockRejectedValue(new ApiClientError(409, VOICE_LIMIT_EXCEEDED, 'VOICE_LIMIT_EXCEEDED: over'))
    const user = userEvent.setup()
    renderContent()

    await clickVoiceActionMenuItem(user, '全話者の声を生成')

    const summary = await screen.findByRole('dialog', { name: '声の生成結果' })
    expect(createVoice).toHaveBeenCalledTimes(4)
    expect(summary).toHaveTextContent('失敗（2）')
    expect(summary).toHaveTextContent('作成できる声の上限に達しました。')

    vi.mocked(listVoices).mockResolvedValue({ voices: [], checked_at: null, complete: true })
    await user.click(screen.getByRole('button', { name: '声の一覧を開く' }))
    expect(await screen.findByRole('heading', { name: 'Manage Voices' })).toBeInTheDocument()
  })

  it('別ドキュメントの作成済みの声を話者へ割り当て、Create を呼ばない', async () => {
    const voice = {
      voice_id: 'voice-shared',
      display_name: 'Shared Velvet',
      speaker_label: 'Shared speaker',
      voice_traits: '暖かく落ち着いた声',
      language_code: 'ja-JP',
      created_at: null,
      created_at_source: 'unknown' as const,
      expire_time: null,
      availability: 'available' as const,
      expiry_state: 'unknown' as const,
      last_checked_at: null,
      usage_count: 1,
    }
    vi.mocked(listVoices).mockResolvedValue({ voices: [voice], checked_at: null, complete: true })
    vi.mocked(getVoice).mockResolvedValue(voice)
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    renderContent(mockDocument, onDraftChange)

    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    const editor = screen.getByRole('dialog')
    await user.click(within(editor).getByRole('button', { name: '割り当てる' }))
    const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
    await user.click(within(library).getByRole('button', { name: '割り当てる' }))

    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Manage Voices' })).not.toBeInTheDocument())
    expect(within(editor).getByText('Voice: Shared Velvet')).toBeInTheDocument()
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(editor).getByRole('button', { name: 'OK' }))
    await waitFor(() => expect(onDraftChange).toHaveBeenCalledWith(expect.objectContaining({
      voice_assignments: [{ speaker: 'Alice', voice_id: 'voice-shared', voice_traits: '暖かく落ち着いた声' }],
    })))
    expect(getVoice).toHaveBeenCalledWith('voice-shared')
    expect(createVoice).not.toHaveBeenCalled()
  })

  it('通常の声作成失敗では安全な再試行メッセージを表示する', async () => {
    vi.mocked(createVoice).mockRejectedValue(new ApiClientError(502, 'VALIDATION_ERROR', 'provider detail'))
    const user = userEvent.setup()
    renderContent()

    await clickVoiceActionMenuItem(user, '全話者の声を生成')

    expect(await screen.findByRole('dialog', { name: '声の生成結果' })).toHaveTextContent('声を作成できませんでした。詳細な原因は不明です。')
  })
})


describe('Character編集の声の仮割当と削除', () => {
  async function openSession() {
    const user = userEvent.setup()
    const onDraftChange = vi.fn()
    renderContent(documentWithVoice(), onDraftChange)
    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    return { user, onDraftChange, dialog: screen.getByRole('dialog') }
  }

  async function assignExisting(user: ReturnType<typeof userEvent.setup>, editor: HTMLElement) {
    const existing = availableVoice('voice_existing')
    vi.mocked(listVoices).mockResolvedValue({ voices: [existing], checked_at: null, complete: true })
    await user.click(within(editor).getByRole('button', { name: '割り当てる' }))
    const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
    await user.click(await within(library).findByRole('button', { name: '割り当てる' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Manage Voices' })).not.toBeInTheDocument())
  }

  it('管理画面で削除中の仮生成声を確定も二重削除もしない', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    vi.mocked(getVoiceUsages).mockResolvedValue({ complete: true, usages: [] })
    vi.mocked(listVoices).mockResolvedValue({ voices: [availableVoice('voice_temp')], checked_at: null, complete: true })
    let finish!: () => void
    vi.mocked(deleteVoice).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve() }))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.click(within(dialog).getByRole('button', { name: '割り当てる' }))
    const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
    await user.click(await within(library).findByRole('checkbox', { name: 'すべて選択' }))
    await user.click(within(library).getByRole('button', { name: '選択した声を削除（1件）' }))
    await user.click(await screen.findByRole('button', { name: '削除' }))
    await user.click(within(library).getByRole('button', { name: '閉じる' }))
    expect(within(dialog).getByRole('button', { name: 'OK' })).toBeDisabled()
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
    await act(async () => finish())
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it.each(['キャンセル', 'Close'])('Generate後の%sは新規声だけ削除し、開く前へ戻す', async (closeButton) => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.click(within(dialog).getByRole('button', { name: closeButton }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(vi.mocked(deleteVoice).mock.calls).toEqual([['voice_temp']])
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(screen.getByLabelText('Aliceを編集'))
    vi.mocked(previewVoice).mockResolvedValue(new Uint8Array([1, 2]))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Alice 再生' }))
    expect(previewVoice).toHaveBeenLastCalledWith('doc-test-1', expect.objectContaining({ voice_id: 'voice_abc' }), fetch, false, expect.any(AbortSignal))
  })

  it('再Generateでは前の仮生成声の削除完了を待って作成する', async () => {
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_temp1', voice_traits: 'synthetic' })
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_temp2', voice_traits: 'synthetic' })
    let finishDelete: (() => void) | undefined
    vi.mocked(deleteVoice).mockImplementationOnce(() => new Promise((resolve) => { finishDelete = () => resolve() }))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    expect(deleteVoice).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp1')
    expect(createVoice).toHaveBeenCalledTimes(1)
    await act(async () => finishDelete?.())
    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(2))
    await user.click(within(dialog).getByRole('button', { name: 'OK' }))
    expect(onDraftChange).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      voice_assignments: [{ speaker: 'Alice', voice_id: 'voice_temp2', voice_traits: 'synthetic' }],
    }))
    expect(deleteVoice).toHaveBeenCalledTimes(1)
  })

  it('仮生成声を削除できなければ再作成もCancelによるCloseも進めない', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    vi.mocked(deleteVoice).mockRejectedValue(new Error('synthetic failure'))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('仮生成した声を削除できません')
    expect(createVoice).toHaveBeenCalledTimes(1)
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    await waitFor(() => expect(deleteVoice).toHaveBeenCalledTimes(2))
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('Generate→既存Assignで仮生成声を削除し、Cancelで既存声を削除しない', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await assignExisting(user, dialog)
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).toHaveBeenCalledTimes(1)
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('既存Assign→Generate→CloseでもAssignした既存声は削除しない', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    const { user, dialog, onDraftChange } = await openSession()
    await assignExisting(user, dialog)
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    expect(deleteVoice).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('AssignだけならCancelで割当を破棄してどの声も削除しない', async () => {
    const { user, dialog, onDraftChange } = await openSession()
    await assignExisting(user, dialog)
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).not.toHaveBeenCalled()
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('作成中にCloseすると返った声を削除してから閉じる', async () => {
    let complete: ((value: Awaited<ReturnType<typeof createVoice>>) => void) | undefined
    vi.mocked(createVoice).mockImplementationOnce(() => new Promise((resolve) => { complete = resolve }))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(dialog).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'OK' })).toBeDisabled()
    await act(async () => complete?.({ speaker: 'Alice', voice_id: 'voice_late', voice_traits: 'synthetic' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_late')
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('再Generateの作成が失敗しても削除済みの仮声を割当に残さない', async () => {
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
      .mockRejectedValueOnce(new ApiClientError(503, 'VOICE_PROVIDER_UNAVAILABLE', 'synthetic'))
    vi.mocked(previewVoice).mockResolvedValue(new Uint8Array([1, 2]))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    const failure = await screen.findByRole('alertdialog')
    await user.click(within(failure).getByRole('button', { name: '閉じる' }))
    await user.click(within(dialog).getByRole('button', { name: 'Alice 再生' }))
    expect(previewVoice).toHaveBeenLastCalledWith('doc-test-1', expect.objectContaining({ voice_id: 'voice_abc' }), fetch, false, expect.any(AbortSignal))
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('仮生成声の削除に失敗したAssignはライブラリを閉じず既存声を割り当てない', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    vi.mocked(deleteVoice).mockRejectedValueOnce(new Error('synthetic'))
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    vi.mocked(listVoices).mockResolvedValue({ voices: [availableVoice('voice_existing')], checked_at: null, complete: true })
    await user.click(within(dialog).getByRole('button', { name: '割り当てる' }))
    const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
    await user.click(await within(library).findByRole('button', { name: '割り当てる' }))
    expect(await within(library).findByRole('alert')).toHaveTextContent('仮生成した声を削除できません')
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
    expect(onDraftChange).not.toHaveBeenCalled()
  })

  it('名前の検証でOKが拒否された場合もCancel時の削除対象を保持する', async () => {
    vi.mocked(createVoice).mockResolvedValue({ speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'synthetic' })
    const { user, dialog, onDraftChange } = await openSession()
    await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
    await user.clear(within(dialog).getByLabelText('キャラクター名'))
    await user.click(within(dialog).getByRole('button', { name: 'OK' }))
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'キャンセル' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(deleteVoice).toHaveBeenCalledExactlyOnceWith('voice_temp')
  })
})

describe('Voice Designの失敗理由と入力保持', () => {
  it.each([false, true])('個別の拒否後に入力を編集して明示的に再実行できる draft=%s', async (isDraft) => {
    const actual = await vi.importActual<typeof import('@/api/voices')>('@/api/voices')
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ error: { code: 'VALIDATION_ERROR', message: 'private sentinel', context: { operation: 'voice_design', reason: 'invalid_argument' } } }), { status: 502 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ speaker: 'Alice', voice_id: 'voice_edited', voice_traits: '編集した合成説明' }), { status: 200 }))
    vi.mocked(createVoice).mockImplementation((id, input, _fetcher, draft) => actual.createVoice(id, input, fetcher, draft))
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    renderContent(documentWithVoice(), onDraftChange, isDraft)
    await user.click(screen.getByLabelText('Aliceを開く'))
    await user.click(screen.getByLabelText('Aliceを編集'))
    const editor = screen.getByRole('dialog')
    await user.click(within(editor).getByRole('button', { name: 'Alice 生成' }))
    const failure = await screen.findByRole('alertdialog')
    expect(failure).toHaveTextContent('入力または設定が拒否されました。詳細な原因は不明です。')
    expect(failure).toHaveTextContent('生成 AI の使用禁止に関するポリシーに抵触する表現や人名の指定がないか確認し、必要な箇所を修正してから再実行してください。')
    expect(failure).toHaveTextContent('Alice')
    expect(failure).not.toHaveTextContent('private sentinel')
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(failure).getByRole('button', { name: '閉じる' }))
    const traits = within(editor).getByLabelText('Alice 特徴')
    expect(traits).toHaveValue('勇敢な少女声')
    await user.clear(traits)
    await user.type(traits, '編集した合成説明')
    await user.click(within(editor).getByRole('button', { name: 'Alice 生成' }))
    await waitFor(() => expect(createVoice).toHaveBeenCalledTimes(2))
    expect(vi.mocked(createVoice).mock.calls.every((call) => Boolean(call[3]) === isDraft)).toBe(true)
    expect(fetcher.mock.calls.map((call) => JSON.parse(call[1].body as string))).toEqual([
      { speaker: 'Alice', voice_traits: '勇敢な少女声' },
      { speaker: 'Alice', voice_traits: '編集した合成説明' },
    ])
    expect(onDraftChange).not.toHaveBeenCalled()
    await user.click(within(editor).getByRole('button', { name: 'OK' }))
    await waitFor(() => expect(onDraftChange).toHaveBeenCalledWith(expect.objectContaining({ voice_assignments: [{ speaker: 'Alice', voice_id: 'voice_edited', voice_traits: '編集した合成説明' }] })))
  })

  it('一括の2人目拒否を再試行してから次へ進み、成功と失敗を一覧にする', async () => {
    const failure = new ApiClientError(502, 'VALIDATION_ERROR', 'private sentinel', { operation: 'voice_design', reason: 'invalid_argument' })
    vi.mocked(createVoice)
      .mockResolvedValueOnce({ speaker: 'ナレーター', voice_id: 'voice_first', voice_traits: '知的な語り手' })
      .mockRejectedValueOnce(failure)
      .mockRejectedValueOnce(failure)
      .mockResolvedValueOnce({ speaker: 'Bob', voice_id: 'voice_last', voice_traits: '合成した低い声' })
    const onDraftChange = vi.fn()
    const user = userEvent.setup()
    const document = {
      ...mockDocument,
      source_fountain: mockDocument.source_fountain + '\n@Bob\nSynthetic line.\n',
      analysis: { ...mockDocument.analysis, characters: [...mockDocument.analysis.characters, { ...mockDocument.analysis.characters[0], name: 'Bob', voice_traits: '合成した低い声' }] },
      voice_assignments: [{ speaker: '既存人物', voice_id: 'voice_existing', voice_traits: '既存の説明' }],
    }
    renderContent(document, onDraftChange, true)
    await clickVoiceActionMenuItem(user, '全話者の声を生成')
    const summary = await screen.findByRole('dialog', { name: '声の生成結果' })
    expect(vi.mocked(createVoice).mock.calls.map((call) => call[1].speaker)).toEqual(['ナレーター', 'Alice', 'Alice', 'Bob'])
    expect(vi.mocked(createVoice).mock.calls.every((call) => call[3] === true)).toBe(true)
    const groups = within(summary).getAllByRole('list')
    expect(groups[0]).toHaveTextContent('ナレーター')
    expect(groups[0]).toHaveTextContent('Bob')
    expect(groups[0]).not.toHaveTextContent('Alice')
    expect(groups[1]).toHaveTextContent('Alice')
    expect(groups[1]).toHaveTextContent('入力または設定が拒否されました。詳細な原因は不明です。')
    expect(summary).not.toHaveTextContent('private sentinel')
    expect(onDraftChange).toHaveBeenCalledTimes(2)
    expect(onDraftChange).toHaveBeenLastCalledWith({ voice_assignments: [...document.voice_assignments,
      { speaker: 'ナレーター', voice_id: 'voice_first', voice_traits: '知的な語り手' },
      { speaker: 'Bob', voice_id: 'voice_last', voice_traits: '合成した低い声' },
    ] })
  })

  it('英語の一括失敗も理由・対処を表示する', async () => {
    vi.mocked(createVoice).mockRejectedValue(new ApiClientError(502, 'VALIDATION_ERROR', 'private sentinel', { operation: 'voice_design', reason: 'invalid_argument' }))
    const user = userEvent.setup()
    renderContent(mockDocument, undefined, false, 'en')
    await clickVoiceActionMenuItem(user, 'Generate all voices')
    const failure = await screen.findByRole('dialog', { name: 'Voice generation results' })
    expect(failure).toHaveTextContent('The input or settings were rejected. The specific cause is unknown.')
    expect(failure).toHaveTextContent('Check for personal names or wording that may violate the Generative AI Prohibited Use Policy. Make any necessary changes, then try again.')
    expect(failure).not.toHaveTextContent('private sentinel')
  })
})

it('英語の個別作成で結果不明を示し、一覧確認を案内する', async () => {
  vi.mocked(createVoice).mockRejectedValueOnce(new ApiClientError(502, 'VALIDATION_ERROR', 'private sentinel', {
    operation: 'voice_design', reason: 'transport_unknown',
  }))
  const user = userEvent.setup()
  renderContent(mockDocument, undefined, true, 'en')
  await user.click(screen.getByLabelText('Expand Alice'))
  await user.click(screen.getByLabelText('Edit Alice'))
  await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Alice Generate' }))
  const failure = await screen.findByRole('alertdialog')
  expect(failure).toHaveTextContent('The connection was interrupted. It is unknown whether the voice was created.')
  expect(failure).toHaveTextContent('Reload the voice library and check for a created voice before creating it again.')
  expect(failure).not.toHaveTextContent('private sentinel')
  expect(createVoice).toHaveBeenCalledTimes(1)
})

it('一括で最初の失敗を再試行し、成功した声を重複なく保持する', async () => {
  const voice = { speaker: 'ナレーター', voice_id: 'voice_retry', voice_traits: '知的な語り手' }
  vi.mocked(createVoice)
    .mockRejectedValueOnce(new ApiClientError(503, 'VOICE_PROVIDER_UNAVAILABLE', 'Synthetic failure'))
    .mockResolvedValueOnce(voice)
    .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_alice', voice_traits: '勇敢な少女声' })
  const onDraftChange = vi.fn()
  const user = userEvent.setup()
  renderContent(mockDocument, onDraftChange, false)
  await clickVoiceActionMenuItem(user, '全話者の声を生成')
  const summary = await screen.findByRole('dialog', { name: '声の生成結果' })
  expect(createVoice).toHaveBeenCalledTimes(3)
  expect(vi.mocked(createVoice).mock.calls[0]).toEqual(vi.mocked(createVoice).mock.calls[1])
  expect(onDraftChange).toHaveBeenCalledTimes(2)
  expect(summary).toHaveTextContent('生成済み（2）')
  expect(summary).toHaveTextContent('失敗（0）')
})

it('一括生成中に画面が破棄されたら、遅い失敗から再試行や割当を行わない', async () => {
  let reject: ((error: Error) => void) | undefined
  vi.mocked(createVoice).mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail }))
  const onDraftChange = vi.fn()
  const user = userEvent.setup()
  const { unmount } = renderContent(mockDocument, onDraftChange)
  await clickVoiceActionMenuItem(user, '全話者の声を生成')
  unmount()
  await act(async () => { reject?.(new Error('private sentinel')) })
  expect(createVoice).toHaveBeenCalledTimes(1)
  expect(onDraftChange).not.toHaveBeenCalled()
})

it('文書切替後に旧文書の生成成功が届いても割当や後続生成を行わない', async () => {
  let complete: ((value: Awaited<ReturnType<typeof createVoice>>) => void) | undefined
  vi.mocked(createVoice).mockImplementationOnce(() => new Promise((resolve) => { complete = resolve }))
  const onDraftChange = vi.fn()
  const user = userEvent.setup()
  const view = renderContent(mockDocument, onDraftChange)
  await clickVoiceActionMenuItem(user, '全話者の声を生成')
  view.rerender(<LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider>
    <AnalysisContent document={{ ...mockDocument, document_id: 'other-document' }} onDraftChange={onDraftChange} titleMode="editable" />
  </VoiceLibraryProvider></LocaleProvider>)
  await act(async () => { complete?.({ speaker: 'ナレーター', voice_id: 'voice_old', voice_traits: '合成の声' }) })
  expect(createVoice).toHaveBeenCalledTimes(1)
  expect(onDraftChange).not.toHaveBeenCalled()
  expect(screen.queryByRole('dialog', { name: '声の生成結果' })).not.toBeInTheDocument()
  expect(await getVoiceActionMenuItem(user, '全話者の声を生成')).not.toHaveAttribute('aria-disabled', 'true')
})

it('contextのない503を一括作成ダイアログへ接続する', async () => {
  vi.mocked(createVoice).mockRejectedValue(new ApiClientError(503, 'VOICE_PROVIDER_UNAVAILABLE', 'private sentinel'))
  const user = userEvent.setup()
  renderContent()
  await clickVoiceActionMenuItem(user, '全話者の声を生成')
  const failure = await screen.findByRole('dialog', { name: '声の生成結果' })
  expect(createVoice).toHaveBeenCalledTimes(4)
  expect(failure).toHaveTextContent('音声生成サービスが一時的に利用できません。')
  expect(failure).toHaveTextContent('時間をおいてから、同じ内容で再試行してください。')
  expect(failure).not.toHaveTextContent('private sentinel')
})


it.each([false, true])('previews current Check text with multiple unassigned candidates before outer Cancel (draft=%s)', async (isDraft) => {
  const a = { ...availableVoice('voice_candidate_a'), display_name: 'Candidate A' }
  const b = { ...availableVoice('voice_candidate_b'), display_name: 'Candidate B' }
  vi.mocked(listVoices).mockResolvedValue({ voices: [a, b], checked_at: null, complete: true })
  vi.mocked(getVoice).mockImplementation(async (id) => id === a.voice_id ? a : id === b.voice_id ? b : availableVoice(id))
  vi.mocked(previewVoice).mockResolvedValue(new Uint8Array(2))
  const onDraftChange = vi.fn(), user = userEvent.setup()
  renderContent(documentWithVoice(), onDraftChange, isDraft)
  await user.click(screen.getByLabelText('Aliceを開く'))
  await user.click(screen.getByLabelText('Aliceを編集'))
  const editor = screen.getByRole('dialog')
  const text = within(editor).getByRole('textbox', { name: 'Alice チェック用文章' })
  await user.clear(text)
  await user.type(text, 'Latest synthetic text')
  await user.click(within(editor).getByRole('button', { name: '割り当てる' }))
  const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
  await user.click(await within(library).findByRole('button', { name: 'Candidate A を試聴' }))
  await user.click(within(library).getByRole('button', { name: 'Candidate B を試聴' }))
  expect(previewVoice).toHaveBeenCalledWith('doc-test-1', { voice_id: a.voice_id, text: 'Latest synthetic text' }, fetch, isDraft, expect.any(AbortSignal))
  expect(previewVoice).toHaveBeenCalledWith('doc-test-1', { voice_id: b.voice_id, text: 'Latest synthetic text' }, fetch, isDraft, expect.any(AbortSignal))
  expect(createVoice).not.toHaveBeenCalled()
  expect(onDraftChange).not.toHaveBeenCalled()
  await user.click(within(library).getAllByRole('button', { name: '割り当てる' })[1])
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Manage Voices' })).not.toBeInTheDocument())
  expect(text).toHaveValue('Latest synthetic text')
  await user.click(within(editor).getByRole('button', { name: 'キャンセル' }))
  expect(onDraftChange).not.toHaveBeenCalled()
  expect(deleteVoice).not.toHaveBeenCalled()
})


it('never automatically recreates a voice after an unknown batch creation result', async () => {
  vi.mocked(createVoice)
    .mockRejectedValueOnce(new ApiClientError(502, 'VALIDATION_ERROR', 'Synthetic failure', { operation: 'voice_design', reason: 'transport_unknown' }))
    .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_alice', voice_traits: 'Synthetic' })
  const user = userEvent.setup()
  renderContent()
  await clickVoiceActionMenuItem(user, '全話者の声を生成')
  await screen.findByRole('dialog', { name: '声の生成結果' })
  expect(vi.mocked(createVoice).mock.calls.map((call) => call[1].speaker)).toEqual(['ナレーター', 'Alice'])
})

it.each([
  ['ja', 'Voice名を取得中…', 'Aliceを開く', 'Aliceを編集'],
  ['en', 'Loading Voice name…', 'Expand Alice', 'Edit Alice'],
] as const)('shows Voice name loading until lookup resolves in the pane and editor (%s)', async (locale, loading, expand, edit) => {
  let finish!: (voice: VoiceSummary) => void
  vi.mocked(listVoices).mockImplementationOnce(() => new Promise((resolve) => {
    finish = voice => resolve({ voices: [voice], complete: true, checked_at: null })
  }))
  const user = userEvent.setup()
  renderContent(documentWithVoice(), undefined, false, locale)
  const header = screen.getByRole('button', { name: expand })
  expect(within(header).getByRole('status')).toHaveTextContent(loading)
  expect(header).not.toHaveTextContent('voice_abc')
  await user.click(header)
  await user.click(screen.getByRole('button', { name: edit }))
  const editor = screen.getByRole('dialog')
  expect(within(editor).getByRole('status')).toHaveTextContent(loading)
  await act(async () => { finish({ ...availableVoice('voice_abc'), display_name: 'Warm Velvet' }) })
  expect(await within(editor).findByText('Voice: Warm Velvet')).toBeInTheDocument()
  expect(header).toHaveTextContent('Voice: Warm Velvet')
  expect(within(header).queryByRole('status')).not.toBeInTheDocument()
  expect(within(editor).queryByRole('status')).not.toBeInTheDocument()
})

it.each(['nameless', 'failed'] as const)('does not keep loading after a %s Voice lookup', async (outcome) => {
  if (outcome === 'failed') vi.mocked(listVoices).mockRejectedValueOnce(new Error('Synthetic failure'))
  else vi.mocked(listVoices).mockResolvedValueOnce({ voices: [availableVoice('voice_abc')], complete: true, checked_at: null })
  renderContent(documentWithVoice())
  const header = screen.getByRole('button', { name: 'Aliceを開く' })
  expect(within(header).getByRole('status')).toHaveTextContent('Voice名を取得中…')
  await waitFor(() => expect(within(header).queryByRole('status')).not.toBeInTheDocument())
  expect(header).toHaveTextContent('voice_abc')
  if (outcome === 'failed') expect(header).not.toHaveTextContent('利用不可')
})

it('shows assigned Voice names and unassigned state before the TP badge', async () => {
  vi.mocked(listVoices).mockResolvedValue({ voices: [{ ...availableVoice('voice_abc'), display_name: 'Warm Velvet' }], checked_at: null, complete: true })
  renderContent({ ...documentWithVoice(), analysis: { ...mockDocument.analysis, characters: [{ ...mockDocument.analysis.characters[0], related_turning_points: [1] }] } })
  const header = screen.getByRole('button', { name: 'Aliceを開く' })
  await waitFor(() => expect(header).toHaveTextContent('Voice: Warm Velvet'))
  expect(header.textContent!.indexOf('Warm Velvet')).toBeLessThan(header.textContent!.indexOf('TP1'))
  expect(screen.getByRole('button', { name: 'ナレーターを開く' })).toHaveTextContent('未割当')
})

it('renders desktop voice assignments from the local registry and preserves unknown IDs', async () => {
  window.narravantDesktop = { openSettings: vi.fn(), exportDocument: vi.fn(), onCloseRequest: vi.fn() }
  vi.mocked(listVoices).mockRejectedValueOnce(new Error('offline'))
  vi.mocked(listVoiceRegistryLabels).mockResolvedValue([{ voice_id: 'voice_abc', display_name: 'Local voice' }])
  const onDraftChange = vi.fn()
  renderContent({
    ...documentWithVoice(),
    voice_assignments: [
      ...documentWithVoice().voice_assignments!,
      { speaker: 'Narrator', voice_id: 'voice_unregistered', voice_traits: 'Measured' },
    ],
  }, onDraftChange)
  await waitFor(() => expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Local voice'))
  expect(screen.getByLabelText('ナレーターを開く')).toHaveTextContent('voice_unregistered')
  expect(getVoice).not.toHaveBeenCalled()
  expect(listVoices).toHaveBeenCalledTimes(1)
  expect(onDraftChange).not.toHaveBeenCalled()
})

it('shows generated names immediately, deletes replaced temporary voices and restores the original on Cancel', async () => {
  vi.mocked(listVoices).mockResolvedValue({ voices: [{ ...availableVoice('voice_abc'), display_name: 'Original Voice' }], checked_at: null, complete: true })
  vi.mocked(createVoice)
    .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_temp_first', voice_traits: 'Synthetic', display_name: 'First Voice' })
    .mockResolvedValueOnce({ speaker: 'Alice', voice_id: 'voice_temp_second', voice_traits: 'Synthetic', display_name: 'Second Voice' })
  const user = userEvent.setup(), onDraftChange = vi.fn()
  renderContent(documentWithVoice(), onDraftChange, true)
  await waitFor(() => expect(screen.getByRole('button', { name: 'Aliceを開く' })).toHaveTextContent('Original Voice'))
  await user.click(screen.getByRole('button', { name: 'Aliceを開く' }))
  await user.click(screen.getByRole('button', { name: 'Aliceを編集' }))
  const editor = screen.getByRole('dialog')
  expect(within(editor).getByText('Voice: Original Voice')).toBeInTheDocument()
  await user.click(within(editor).getByRole('button', { name: 'Alice 生成' }))
  expect(await within(editor).findByText('Voice: First Voice')).toBeInTheDocument()
  expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Original Voice')
  await user.click(within(editor).getByRole('button', { name: 'Alice 生成' }))
  expect(await within(editor).findByText('Voice: Second Voice')).toBeInTheDocument()
  expect(deleteVoice).toHaveBeenCalledWith('voice_temp_first')
  await user.click(within(editor).getByRole('button', { name: 'キャンセル' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(screen.getByRole('button', { name: 'Aliceを開く' })).toHaveTextContent('Original Voice')
  expect(vi.mocked(deleteVoice).mock.calls.map(([id]) => id)).toEqual(['voice_temp_first', 'voice_temp_second'])
  expect(onDraftChange).not.toHaveBeenCalled()
})

it('Gemini名の再取得を割当表示へ反映し、文書は変更しない', async () => {
  const original = { ...availableVoice('voice_abc'), display_name: 'Original Gemini voice', last_checked_at: '2026-11-06T00:00:00Z' }
  const refreshed = { ...original, display_name: 'Current Gemini voice', last_checked_at: '2026-11-06T00:01:00Z' }
  vi.mocked(listVoices).mockResolvedValueOnce({ voices: [original], checked_at: null, complete: true })
  vi.mocked(listVoices).mockResolvedValue({ voices: [refreshed], checked_at: null, complete: true })
  const user = userEvent.setup(), onDraftChange = vi.fn()
  renderContent(documentWithVoice(), onDraftChange)
  await waitFor(() => expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Voice: Original Gemini voice'))
  await user.click(screen.getByRole('button', { name: '声を管理' }))
  const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
  expect(await within(library).findByRole('heading', { name: 'Current Gemini voice' })).toBeInTheDocument()
  expect(within(library).queryByRole('textbox')).not.toBeInTheDocument()
  await user.click(within(library).getByRole('button', { name: '閉じる' }))
  expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Voice: Current Gemini voice')
  expect(onDraftChange).not.toHaveBeenCalled()
  await user.click(screen.getByLabelText('Aliceを開く'))
  await user.click(screen.getByLabelText('Aliceを編集'))
  expect(within(screen.getByRole('dialog')).getByText('Voice: Current Gemini voice')).toBeInTheDocument()
})

function desktopKeyChanges() {
  let emit!: (event: 'voiceKeySet' | 'voiceKeyCleared') => void
  vi.mocked(listVoiceRegistryLabels).mockResolvedValue([])
  window.narravantDesktop = {
    openSettings: vi.fn(), exportDocument: vi.fn(), onCloseRequest: vi.fn(),
    onMenuAction: listener => { emit = listener; return () => undefined },
  }
  return (event: 'voiceKeySet' | 'voiceKeyCleared') => act(() => emit(event))
}

it('キー変更後は遅れて届いた旧一覧を捨て、解除時には再取得しない', async () => {
  const changeKey = desktopKeyChanges()
  const onDraftChange = vi.fn()
  const snapshot = (name: string) => ({
    voices: [{ ...availableVoice('voice_abc'), display_name: name }], checked_at: null, complete: true,
  })
  let finish!: (result: ReturnType<typeof snapshot>) => void
  vi.mocked(listVoices).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(snapshot('Current Voice'))
  renderContent(documentWithVoice(), onDraftChange)
  await waitFor(() => expect(listVoices).toHaveBeenCalledTimes(1))
  expect(screen.getByLabelText('Aliceを開く')).toBeEnabled()
  expect(listVoices).toHaveBeenLastCalledWith(undefined, false)
  changeKey('voiceKeySet')
  await waitFor(() => expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Current Voice'))
  await act(async () => finish(snapshot('Old Voice')))
  expect(screen.getByLabelText('Aliceを開く')).toHaveTextContent('Current Voice')
  changeKey('voiceKeyCleared')
  expect(screen.getByLabelText('Aliceを開く')).not.toHaveTextContent('Current Voice')
  expect(listVoices).toHaveBeenCalledTimes(2)
  expect(getVoice).not.toHaveBeenCalled()
  expect(onDraftChange).not.toHaveBeenCalled()
})

it('旧キーで仮作成した声をキー変更後に削除しない', async () => {
  const changeKey = desktopKeyChanges()
  vi.mocked(createVoice).mockResolvedValueOnce({
    speaker: 'Alice', voice_id: 'voice_temp', voice_traits: 'Synthetic', display_name: 'Old Temporary',
  })
  const user = userEvent.setup()
  renderContent(documentWithVoice())
  await user.click(screen.getByLabelText('Aliceを開く'))
  await user.click(screen.getByLabelText('Aliceを編集'))
  const dialog = screen.getByRole('dialog')
  await user.click(within(dialog).getByRole('button', { name: 'Alice 生成' }))
  expect(await within(dialog).findByText('Voice: Old Temporary')).toBeInTheDocument()
  changeKey('voiceKeySet')
  const editor = screen.getByRole('dialog')
  expect(within(editor).queryByText('Voice: Old Temporary')).not.toBeInTheDocument()
  await user.click(within(editor).getByRole('button', { name: 'キャンセル' }))
  expect(deleteVoice).not.toHaveBeenCalled()
})

it('キー変更で旧プロジェクトの削除確認を閉じる', async () => {
  const changeKey = desktopKeyChanges()
  const user = userEvent.setup()
  vi.mocked(getVoiceUsages).mockResolvedValue({ complete: true, usages: [] })
  renderContent(documentWithVoice())
  await waitFor(() => expect(listVoices).toHaveBeenCalledTimes(1))
  await user.click(screen.getByRole('button', { name: '声を管理' }))
  const library = await screen.findByRole('dialog', { name: 'Manage Voices' })
  await user.click(await within(library).findByRole('checkbox', { name: 'すべて選択' }))
  expect(listVoices).toHaveBeenLastCalledWith(undefined, true)
  await user.click(within(library).getByRole('button', { name: '選択した声を削除（1件）' }))
  expect(await screen.findByRole('alertdialog')).toBeVisible()
  changeKey('voiceKeySet')
  await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  expect(screen.queryByRole('dialog', { name: 'Manage Voices' })).not.toBeInTheDocument()
  expect(deleteVoice).not.toHaveBeenCalled()
})
