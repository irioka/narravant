import { toast } from 'sonner'
import { useVoiceLibrary, VoiceLibraryProvider } from '@/features/analysis/VoiceLibraryProvider'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ComponentProps } from 'react'

import { createVoice, type VoiceSummary } from '@/api/voices'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { deleteVoice, getVoice, getVoiceUsages, listVoices } from '@/api/voices'
import { VoiceLibraryDialog } from './VoiceLibraryDialog'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

vi.mock('@/api/voices', () => ({
  createVoice: vi.fn(),
  deleteVoice: vi.fn(),
  getVoice: vi.fn(),
  getVoiceUsages: vi.fn(),
  listVoices: vi.fn(),
}))

const activeVoice: VoiceSummary = {
  voice_id: 'voice_saved_1',
  display_name: 'Alice',
  speaker_label: 'Alice',
  voice_traits: 'warm and clear',
  language_code: 'ja-JP',
  created_at: null,
  created_at_source: 'unknown',
  expire_time: null,
  availability: 'available',
  expiry_state: 'unknown',
  last_checked_at: null,
  usage_count: 1,
}

function renderDialog(props: Partial<ComponentProps<typeof VoiceLibraryDialog>> = {}) {
  return render(
    <LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider loadOnMount={false}>
      <VoiceLibraryDialog open onOpenChange={() => undefined} {...props} />
    </VoiceLibraryProvider></LocaleProvider>,
  )
}

afterEach(() => cleanup())
beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice], checked_at: null, complete: true })
  vi.mocked(getVoice).mockResolvedValue(activeVoice)
  vi.mocked(getVoiceUsages).mockResolvedValue({
    usages: [{ document_id: 'doc-a', title: 'Synthetic story', speaker: 'Alice' }],
    complete: true,
  })
  vi.mocked(deleteVoice).mockResolvedValue(undefined)
})

describe('VoiceLibraryDialog', () => {
  it.each([false, true])('Gemini に存在する声だけを表示する (割当モード %s)', async (assign) => {
    const merge = vi.fn()
    const voices: VoiceSummary[] = [activeVoice,
      { ...activeVoice, voice_id: 'voice_old', display_name: 'Gone', availability: 'missing' },
      { ...activeVoice, voice_id: 'voice_unknown', display_name: 'Unknown', availability: 'unknown' }]
    vi.mocked(listVoices).mockResolvedValue({ voices, checked_at: null, complete: false })
    renderDialog({ onVoicesChange: merge, onSelect: assign ? vi.fn() : undefined })
    expect(await screen.findByText('Alice')).toBeVisible()
    expect(screen.queryByText('Gone')).toBeNull()
    expect(screen.queryByText('Unknown')).toBeNull()
    expect(screen.getByText('(0/1)')).toBeVisible()
    expect(merge).toHaveBeenCalledWith(voices)
  })
  it('再読み込み失敗時は直前の選択と一覧を破棄する', async () => {
    const user = userEvent.setup()
    renderDialog()
    await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
    vi.mocked(listVoices).mockRejectedValueOnce(new Error('offline'))
    await user.click(screen.getByRole('button', { name: '再読み込み' }))
    expect(await screen.findByRole('alert')).toBeVisible()
    expect(screen.queryByText('Alice')).toBeNull()
    expect(screen.getByText('(0/0)')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '再読み込み' }))
    expect(await screen.findByRole('checkbox', { name: 'Alice を選択' })).not.toBeChecked()
  })

  it('作成日時と有効期限を秒まで表示する', async () => {
    const voice = {
      ...activeVoice,
      created_at: '2026-10-01T03:54:51Z',
      created_at_source: 'local_response' as const,
      expire_time: '2027-10-01T03:54:51Z',
    }
    vi.mocked(listVoices).mockResolvedValue({ voices: [voice], checked_at: null, complete: true })
    renderDialog()

    expect(await screen.findByRole('listitem')).toHaveTextContent(
      /作成日時: \d{4}\/\d{1,2}\/\d{1,2} \d{2}:\d{2}:\d{2}、有効期限: \d{4}\/\d{1,2}\/\d{1,2} \d{2}:\d{2}:\d{2}/,
    )
  })

  it('期限不明でも存在確認済みの声を選び、Create を呼ばない', async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn()
    renderDialog({ onSelect })

    await user.click(await screen.findByRole('button', { name: '割り当てる' }))

    await waitFor(() => expect(onSelect).toHaveBeenCalledWith(activeVoice))
    expect(getVoice).toHaveBeenCalledWith(activeVoice.voice_id)
    expect(listVoices).toHaveBeenCalledTimes(1)
    expect(createVoice).not.toHaveBeenCalled()
  })

  it('利用先を確認してから二重送信を防ぎ、削除後に状態を通知する', async () => {
    const user = userEvent.setup()
    const onVoiceDeleted = vi.fn()
    let finishDelete: (() => void) | undefined
    vi.mocked(deleteVoice).mockImplementationOnce(() => new Promise((resolve) => {
      finishDelete = () => resolve(undefined)
    }))
    renderDialog({ onVoiceDeleted })

    await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
    await user.click(screen.getByRole('button', { name: '選択した声を削除（1件）' }))
    const confirmation = within(await screen.findByRole('alertdialog'))
    expect(confirmation.getByRole('term')).toHaveTextContent('Alice')
    expect(confirmation.getByRole('definition')).toHaveTextContent('Synthetic story')
    expect(confirmation.getByRole('definition')).toHaveTextContent('Alice')
    expect(getVoiceUsages).toHaveBeenCalledWith(activeVoice.voice_id)
    const confirmButton = screen.getByRole('button', { name: '削除' })
    fireEvent.click(confirmButton)
    fireEvent.click(confirmButton)

    await waitFor(() => expect(deleteVoice).toHaveBeenCalledTimes(1))
    expect(confirmButton).toBeDisabled()
    finishDelete?.()
    await waitFor(() => expect(onVoiceDeleted).toHaveBeenCalledWith(activeVoice))
  })

  it('再取得中は古い一覧から削除を始められず、取得後に削除できる', async () => {
    let finishRefresh: ((result: Awaited<ReturnType<typeof listVoices>>) => void) | undefined
    vi.mocked(listVoices)
      .mockResolvedValueOnce({ voices: [activeVoice], checked_at: null, complete: true })
      .mockImplementationOnce(() => new Promise((resolve) => { finishRefresh = resolve }))
    const onVoicesChange = vi.fn()
    const user = userEvent.setup()
    renderDialog({ onVoicesChange })

    expect(await screen.findByRole('heading', { name: 'Alice' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '再読み込み' }))
    await waitFor(() => expect(listVoices).toHaveBeenCalledTimes(2))
    expect(screen.getByRole('checkbox', { name: 'Alice を選択' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '閉じる' })).toBeEnabled()
    await act(async () => {
      finishRefresh?.({ voices: [activeVoice], checked_at: null, complete: true })
    })
    await user.click(screen.getByRole('checkbox', { name: 'Alice を選択' }))
    await user.click(screen.getByRole('button', { name: '選択した声を削除（1件）' }))
    await screen.findByRole('alertdialog')
    await user.click(screen.getByRole('button', { name: '削除' }))

    await waitFor(() => expect(onVoicesChange).toHaveBeenLastCalledWith([]))

    expect(screen.queryByRole('heading', { name: 'Alice' })).not.toBeInTheDocument()
    expect(screen.getByText('削除済み')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '結果を閉じる' }))
    expect(screen.queryByText('削除済み')).toBeNull()
    expect(screen.queryByRole('heading', { name: 'Alice' })).toBeNull()
    expect(onVoicesChange).toHaveBeenLastCalledWith([])
  })

  it('全選択した声と利用先をまとめて確認し、キャンセルでは削除しない', async () => {
    const user = userEvent.setup()
    const second = { ...activeVoice, voice_id: 'voice_saved_2', speaker_label: 'Bob', display_name: 'Bob' }
    vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice, second], checked_at: null, complete: true })
    vi.mocked(getVoiceUsages).mockImplementation(async (id) => ({
      usages: [{ document_id: 'doc-a', title: 'Synthetic story', speaker: id === activeVoice.voice_id ? 'Alice' : 'Bob' }],
      complete: true,
    }))
    renderDialog()
    expect(await screen.findByRole('button', { name: '選択した声を削除（0件）' })).toBeDisabled()
    expect(await screen.findByText('(0/2)')).toBeInTheDocument()
    await user.click(screen.getByRole('checkbox', { name: 'すべて選択' }))
    expect(screen.getByText('(2/2)')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '選択した声を削除（2件）' }))
    const dialog = await screen.findByRole('alertdialog')
    const names = within(dialog).getAllByRole('term')
    expect(names.map(node => node.textContent)).toEqual(['Alice', 'Bob'])
    const usages = within(dialog).getAllByRole('definition')
    expect(usages[0]).toHaveTextContent('Synthetic story')
    expect(usages[0]).toHaveTextContent('Alice')
    expect(usages[1]).toHaveTextContent('Synthetic story')
    expect(usages[1]).toHaveTextContent('Bob')
    expect(deleteVoice).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'キャンセル' }))
    expect(deleteVoice).not.toHaveBeenCalled()
    expect(screen.getByRole('checkbox', { name: 'Alice を選択' })).toBeChecked()
    await user.click(screen.getByRole('checkbox', { name: 'すべて選択' }))
    expect(screen.getByRole('checkbox', { name: 'Bob を選択' })).not.toBeChecked()
    expect(screen.getByText('(0/2)')).toBeInTheDocument()
  })

  it('選択した声だけを順番に削除し、途中失敗では成功分を通知して残りの選択を保持する', async () => {
    const user = userEvent.setup()
    const second = { ...activeVoice, voice_id: 'voice_saved_2', speaker_label: 'Bob', display_name: 'Bob' }
    const third = { ...activeVoice, voice_id: 'voice_saved_3', speaker_label: 'Carol', display_name: 'Carol' }
    const untouched = { ...activeVoice, voice_id: 'voice_saved_4', speaker_label: 'Dave', display_name: 'Dave' }
    const onVoiceDeleted = vi.fn()
    const onVoicesChange = vi.fn()
    vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice, second, third, untouched], checked_at: null, complete: true })
    vi.mocked(deleteVoice).mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error('synthetic failure'))
    renderDialog({ onVoiceDeleted, onVoicesChange })
    await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
    await user.click(screen.getByRole('checkbox', { name: 'Bob を選択' }))
    await user.click(screen.getByRole('checkbox', { name: 'Carol を選択' }))
    await user.click(screen.getByRole('button', { name: '選択した声を削除（3件）' }))
    await screen.findByRole('alertdialog')
    await user.click(screen.getByRole('button', { name: '削除' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(vi.mocked(deleteVoice).mock.calls.map(([id]) => id)).toEqual([activeVoice.voice_id, second.voice_id])
    expect(onVoiceDeleted).toHaveBeenCalledExactlyOnceWith(activeVoice)
    expect(onVoicesChange).toHaveBeenLastCalledWith([second, third, untouched])
    expect(screen.queryByRole('checkbox', { name: 'Alice を選択' })).not.toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Bob を選択' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Carol を選択' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Dave を選択' })).not.toBeChecked()
    expect(screen.getByRole('alert')).toHaveTextContent('1件を削除しました')
  })

  it('複数の削除が成功すると選択を解除し、未選択の声を保持する', async () => {
    const user = userEvent.setup()
    const second = { ...activeVoice, voice_id: 'voice_saved_2', speaker_label: 'Bob', display_name: 'Bob' }
    const third = { ...activeVoice, voice_id: 'voice_saved_3', speaker_label: 'Carol', display_name: 'Carol' }
    const onVoiceDeleted = vi.fn()
    const onVoicesChange = vi.fn()
    const onSelect = vi.fn()
    vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice, second, third], checked_at: null, complete: true })
    renderDialog({ onVoiceDeleted, onVoicesChange, onSelect })
    await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
    await user.click(screen.getByRole('checkbox', { name: 'Bob を選択' }))
    expect(screen.getByRole('checkbox', { name: 'すべて選択' })).toBePartiallyChecked()
    expect(onSelect).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '選択した声を削除（2件）' }))
    await screen.findByRole('alertdialog')
    await user.click(screen.getByRole('button', { name: '削除' }))
    await waitFor(() => expect(onVoiceDeleted).toHaveBeenCalledTimes(2))
    expect(toast.success).toHaveBeenCalledWith('2件の声を削除しました。')
    expect(vi.mocked(deleteVoice).mock.calls.map(([id]) => id)).toEqual([activeVoice.voice_id, second.voice_id])
    expect(onVoicesChange).toHaveBeenLastCalledWith([third])
    expect(screen.getByRole('checkbox', { name: 'Carol を選択' })).not.toBeChecked()
    expect(screen.getByRole('button', { name: '選択した声を削除（0件）' })).toBeDisabled()
  })

  it('選択中の1件でも利用先が不完全なら一括削除を始めない', async () => {
    const user = userEvent.setup()
    const second = { ...activeVoice, voice_id: 'voice_saved_2', speaker_label: 'Bob', display_name: 'Bob' }
    vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice, second], checked_at: null, complete: true })
    vi.mocked(getVoiceUsages).mockImplementation(async (id) => ({ usages: [], complete: id !== second.voice_id }))
    renderDialog()
    await screen.findByRole('heading', { name: 'Alice' })
    await user.click(screen.getByRole('checkbox', { name: 'すべて選択' }))
    await user.click(screen.getByRole('button', { name: '選択した声を削除（2件）' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('利用先を完全に確認できません')
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    expect(deleteVoice).not.toHaveBeenCalled()
  })

  it('期限切れの声は割当に選べない', async () => {
    const expired = { ...activeVoice, expiry_state: 'expired' as const }
    vi.mocked(listVoices).mockResolvedValue({ voices: [expired], checked_at: null, complete: true })
    vi.mocked(getVoice).mockResolvedValue(expired)
    renderDialog({ onSelect: vi.fn() })

    expect(await screen.findByRole('button', { name: '割り当てる' })).toBeDisabled()
  })
})

function SharedDeletion() {
  const { markDeleted } = useVoiceLibrary()
  return <button onClick={() => markDeleted(activeVoice)}>Delete shared</button>
}

it('rejects delayed Assign after a deletion in the shared management state', async () => {
  let finish!: (voice: VoiceSummary) => void
  vi.mocked(getVoice).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve }))
  const onSelect = vi.fn()
  render(<LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'en' })}><VoiceLibraryProvider loadOnMount={false}><SharedDeletion /><VoiceLibraryDialog open onOpenChange={() => undefined} onSelect={onSelect} /></VoiceLibraryProvider></LocaleProvider>)
  fireEvent.click(await screen.findByRole('button', { name: 'Assign' }))
  await waitFor(() => expect(getVoice).toHaveBeenCalledTimes(1))
  fireEvent.click(screen.getByText('Delete shared'))
  await act(async () => finish(activeVoice))
  expect(onSelect).not.toHaveBeenCalled()
  expect(screen.queryByRole('button', { name: 'Assign' })).not.toBeInTheDocument()
  expect(screen.getByRole('alert')).toBeInTheDocument()
})

it('Geminiの名前を表示専用で示し、名前がない場合はVoice IDで識別する', async () => {
  const named = { ...activeVoice, display_name: 'Gemini voice' }
  const unnamed = { ...activeVoice, voice_id: 'voice_unnamed', display_name: null, speaker_label: 'Speaker label' }
  vi.mocked(listVoices).mockResolvedValue({ voices: [named, unnamed], checked_at: null, complete: true })
  renderDialog()
  expect(await screen.findByRole('heading', { name: 'Gemini voice' })).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: 'voice_unnamed' })).toBeInTheDocument()
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
  expect(screen.getByText('Voice名はGeminiのdisplay_nameです。現在のGemini APIでは作成後に変更できません。')).toBeInTheDocument()
})

function ManageButton() {
  const { openManagement } = useVoiceLibrary()
  return <button onClick={openManagement}>Manage</button>
}

it('管理を閉じて再表示でき、中止で処理中だけ完了し次の削除を送らない', async () => {
  const user = userEvent.setup()
  const second = { ...activeVoice, voice_id: 'voice_second', display_name: 'Bob' }
  vi.mocked(listVoices).mockResolvedValue({ voices: [activeVoice, second], checked_at: null, complete: true })
  let finish!: () => void
  vi.mocked(deleteVoice).mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(undefined) }))
  render(<LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><VoiceLibraryProvider loadOnMount={false}><ManageButton /></VoiceLibraryProvider></LocaleProvider>)
  await user.click(screen.getByText('Manage'))
  await screen.findByRole('heading', { name: 'Alice' })
  await user.click(screen.getByRole('checkbox', { name: 'すべて選択' }))
  await user.click(screen.getByRole('button', { name: '選択した声を削除（2件）' }))
  await user.click(await screen.findByRole('button', { name: '削除' }))
  await user.click(screen.getByRole('button', { name: '閉じる' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  await user.click(screen.getByText('Manage'))
  await user.click(await screen.findByRole('button', { name: '削除を中止' }))
  await act(async () => finish())
  expect(await screen.findByText('削除済み')).toBeInTheDocument()
  expect(screen.getByText('未処理')).toBeInTheDocument()
  expect(deleteVoice).toHaveBeenCalledExactlyOnceWith(activeVoice.voice_id)
})

it('削除応答の消失後に一覧で消失を照合し再送しない', async () => {
  const user = userEvent.setup()
  vi.mocked(deleteVoice).mockImplementationOnce(async () => {
    vi.mocked(listVoices).mockResolvedValue({ voices: [{ ...activeVoice, availability: 'missing' }], checked_at: null, complete: true })
    throw new TypeError('lost')
  })
  renderDialog()
  await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
  await user.click(screen.getByRole('button', { name: '選択した声を削除（1件）' }))
  await user.click(await screen.findByRole('button', { name: '削除' }))
  expect(await screen.findByText('照合済み（声なし）')).toBeInTheDocument()
  expect(listVoices).toHaveBeenCalledTimes(2)
  expect(deleteVoice).toHaveBeenCalledTimes(1)
})

it('結果不明の間は古い一覧で再送を許さず、新しい照合を待つ', async () => {
  const user = userEvent.setup()
  const snapshot = { voices: [activeVoice, { ...activeVoice, voice_id: 'voice_b', display_name: 'Bob' }], checked_at: null, complete: true }
  let finish!: () => void
  vi.mocked(listVoices).mockResolvedValueOnce(snapshot)
    .mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(snapshot) }))
    .mockRejectedValueOnce(new Error('offline')).mockResolvedValue(snapshot)
  vi.mocked(deleteVoice).mockRejectedValueOnce(new Error('lost'))
  renderDialog()
  await user.click(await screen.findByRole('checkbox', { name: 'Alice を選択' }))
  await user.click(screen.getByRole('button', { name: '再読み込み' }))
  expect(screen.getByRole('button', { name: '選択した声を削除（1件）' })).toBeDisabled()
  await act(async () => finish())
  await user.click(screen.getByRole('button', { name: '選択した声を削除（1件）' }))
  await user.click(await screen.findByRole('button', { name: '削除' }))
  expect(await screen.findByText('結果不明・一覧を再読み込み')).toBeVisible()
  expect(screen.getByRole('checkbox', { name: 'Alice を選択' })).toBeDisabled()
  expect(screen.getByRole('checkbox', { name: 'Bob を選択' })).toBeDisabled()
  await user.click(screen.getByRole('button', { name: '再読み込み' }))
  expect(await screen.findByText('照合済み（声あり）')).toBeVisible()
  expect(screen.getByRole('checkbox', { name: 'Bob を選択' })).toBeEnabled()
  expect(deleteVoice).toHaveBeenCalledTimes(1)
})
