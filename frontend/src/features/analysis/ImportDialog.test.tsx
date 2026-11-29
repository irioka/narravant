import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { getImportGenerationOptions, importDocument } from '@/api/documents'
import { TooltipProvider } from '@/components/ui/tooltip'
import { LocaleProvider, createLocaleRuntime } from '@/i18n/LocaleProvider'
import type { Locale } from '@/i18n/locale'
import { ImportAction } from './ImportAction'
import { ImportSessionProvider, useImportSession } from './ImportSessionProvider'

vi.mock('@/api/documents', () => ({
  getImportGenerationOptions: vi.fn(),
  importDocument: vi.fn(),
  discardImportDraft: vi.fn(), shortenDocument: vi.fn(),
}))
vi.mock('@/api/tasks', () => ({ streamTaskProgress: vi.fn(), cancelTask: vi.fn() }))

const options = {
  default_max_duration_minutes: 97,
  min_duration_minutes: 1,
  max_duration_minutes: 1440,
  max_instructions_characters: 4000,
  max_source_characters: 1_000_000,
  max_upload_bytes: 52_428_800,
}

const filePrompt = 'Choose a .fountain, .txt, .pdf, .fdx, or Native JSON (.json) file.'
const limitLabel = 'Estimated playback limit (minutes)'

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.resetAllMocks() })

function renderImport(initialLocale: Locale = 'en') {
  function Controls() {
    const { actions } = useImportSession()
    return (
      <button type="button" data-testid="competing-open" onClick={() => {
        actions.openImport()
        actions.openShortening({ sourceKey: 'other', title: 'Other', sourceFountain: 'Synthetic' })
        void actions.start(new File(['Other'], 'other.txt'))
      }}>Open another composer</button>
    )
  }
  function view(showAction: boolean) {
    return (
    <LocaleProvider runtime={createLocaleRuntime({ initialLocale })}>
      <TooltipProvider>
        <ImportSessionProvider>{showAction && <ImportAction />}<Controls /></ImportSessionProvider>
      </TooltipProvider>
    </LocaleProvider>
    )
  }
  const mounted = render(view(true))
  return (showAction: boolean) => mounted.rerender(view(showAction))
}

it('uses the Japanese estimated-limit label and file instructions', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  renderImport('ja')
  await user.click(screen.getByRole('button', { name: '文書の取り込み' }))
  await screen.findByDisplayValue('97')
  expect(screen.getByRole('textbox', { name: '再生時間の上限目安（分）' })).toBeVisible()
  expect(screen.getByRole('dialog')).toHaveAccessibleDescription(
    '.fountain、.txt、.pdf、.fdx、または Native JSON（.json）のファイルを選んでください。',
  )
})

it('opens the options dialog before choosing a file and starts only after confirmation', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'fake', task_type: 'document_import', status: 'queued' })
  renderImport()

  await user.click(screen.getByRole('button', { name: 'Import document' }))
  const dialog = await screen.findByRole('dialog', { name: 'Import document' })
  expect(dialog).toHaveAccessibleDescription(filePrompt)
  expect(screen.queryByText(/Set an estimated playback limit/)).toBeNull()
  await screen.findByDisplayValue('97')
  const limit = screen.getByRole('textbox', { name: limitLabel })
  expect(screen.getByRole('button', { name: 'Start import' })).toBeDisabled()
  const file = new File(['Synthetic'], 'test.fountain')
  await user.upload(screen.getByLabelText('Source file'), file)
  expect(importDocument).not.toHaveBeenCalled()
  expect(screen.queryByText(filePrompt)).toBeNull()
  await user.type(limit, 'e.+-５')
  expect(limit).toHaveValue('97')
  fireEvent.change(limit, { target: { value: '1.5' } })
  expect(limit).toHaveValue('97')
  await user.clear(limit)
  await user.type(limit, '1441')
  expect(screen.getByRole('button', { name: 'Start import' })).toBeDisabled()
  await user.clear(limit)
  await user.type(limit, '5')
  await user.click(screen.getByRole('button', { name: 'Start import' }))
  expect(importDocument).toHaveBeenCalledExactlyOnceWith(file, undefined, { maxDurationMinutes: 5 })
})

it('disables the limit for JSON selected by picker or drop and omits the limit on submission', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'fake', task_type: 'document_import', status: 'queued' })
  renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  await screen.findByDisplayValue('97')
  const limit = screen.getByRole('textbox', { name: limitLabel })
  const instructions = screen.getByRole('textbox', { name: 'Instructions (optional)' })
  await user.clear(limit)
  await user.type(limit, '1441')
  const longInstructions = '😀'.repeat(4001)
  fireEvent.change(instructions, { target: { value: longInstructions } })
  const picker = screen.getByLabelText('Source file')
  const json = new File(['Synthetic, intentionally not parsed'], 'native.JSON')
  const text = vi.spyOn(json, 'text')
  const fileReader = vi.spyOn(FileReader.prototype, 'readAsText')
  await user.upload(picker, json)
  expect(limit).toBeDisabled()
  expect(limit).toHaveValue('')
  expect(instructions).toBeDisabled()
  expect(instructions).toHaveValue('')

  await user.upload(picker, new File(['Synthetic'], 'regular.fountain'))
  expect(limit).toBeEnabled()
  expect(limit).toHaveValue('1441')
  expect(instructions).toHaveValue(longInstructions)
  expect(screen.getByRole('button', { name: 'Start import' })).toBeDisabled()

  fireEvent.drop(screen.getByText('regular.fountain'), {
    dataTransfer: { files: [json], items: [{ kind: 'file', getAsEntry: () => ({ isFile: true }) }] },
  })
  expect(limit).toBeDisabled()
  expect(instructions).toBeDisabled()
  expect(screen.queryByRole('alert')).toBeNull()
  expect(importDocument).not.toHaveBeenCalled()
  expect(text).not.toHaveBeenCalled()
  expect(fileReader).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: 'Start import' }))
  expect(importDocument).toHaveBeenCalledExactlyOnceWith(json, undefined, { maxDurationMinutes: undefined })
})

it('validates optional instructions and submits the original supported text once', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  vi.mocked(importDocument).mockResolvedValue({ task_id: 'fake', task_type: 'document_import', status: 'queued' })
  renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  await screen.findByDisplayValue('97')
  const file = new File(['Synthetic'], 'story.txt')
  await user.upload(screen.getByLabelText('Source file'), file)
  const instructions = screen.getByRole('textbox', { name: 'Instructions (optional)' })
  const start = screen.getByRole('button', { name: 'Start import' })
  const form = start.closest('form')!
  fireEvent.change(instructions, { target: { value: 'Keep the ending.\x00' } })
  expect(start).toBeDisabled()
  fireEvent.submit(form)
  expect(importDocument).not.toHaveBeenCalled()

  const text = ' \t' + '😀'.repeat(3997) + '\n'
  fireEvent.change(instructions, { target: { value: text } })
  expect(start).toBeEnabled()
  act(() => { fireEvent.submit(form); fireEvent.submit(form) })
  expect(importDocument).toHaveBeenCalledExactlyOnceWith(file, undefined, { maxDurationMinutes: 97, instructions: text })
})

it('keeps import disabled when options fail, retries, and cancels without uploading', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockRejectedValueOnce(new Error('Synthetic failure')).mockResolvedValue(options)
  renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  const retry = await screen.findByRole('button', { name: 'Retry' })
  expect(screen.getByRole('button', { name: 'Start import' })).toBeDisabled()
  await user.click(retry)
  expect(await screen.findByDisplayValue('97')).toBeVisible()
  fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(importDocument).not.toHaveBeenCalled()
})

it('keeps the edited limit when options arrive late and does not start on drop', async () => {
  const user = userEvent.setup()
  let resolve!: (value: typeof options) => void
  vi.mocked(getImportGenerationOptions).mockReturnValue(new Promise((done) => { resolve = done }))
  renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  const limit = screen.getByRole('textbox', { name: limitLabel })
  await user.type(limit, '12')
  const file = new File(['Synthetic'], 'dropped.txt')
  const drop = screen.getByText(filePrompt)
  fireEvent.dragOver(drop, {
    dataTransfer: {
      types: ['Files'],
      get files() { throw new Error('dragover must not read files') },
      get items() { throw new Error('dragover must not read items') },
    },
  })
  fireEvent.drop(drop, {
    dataTransfer: { files: [file], items: [{ kind: 'file', getAsEntry: () => ({ isFile: true }) }] },
  })
  resolve(options)
  expect(await screen.findByText('dropped.txt')).toBeVisible()
  expect(limit).toHaveValue('12')
  expect(importDocument).not.toHaveBeenCalled()
})

it('prevents file navigation outside the drop zone only while the import dialog is open', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  await screen.findByDisplayValue('97')
  const heading = screen.getByRole('heading', { name: 'Import document' })
  const payload = { dataTransfer: { types: ['Files'], files: [new File(['Synthetic'], 'outside.txt')] } }

  expect(fireEvent.dragOver(heading, payload)).toBe(false)
  expect(fireEvent.drop(heading, payload)).toBe(false)
  expect(fireEvent.drop(document.body, payload)).toBe(false)
  expect(fireEvent.drop(heading, { dataTransfer: { types: ['text/plain'] } })).toBe(true)
  expect(screen.getByRole('button', { name: 'Start import' })).toBeDisabled()
  expect(screen.queryByText('outside.txt')).toBeNull()
  expect(importDocument).not.toHaveBeenCalled()

  await user.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(fireEvent.dragOver(document.body, payload)).toBe(true)
  expect(fireEvent.drop(document.body, payload)).toBe(true)
})

it('retains the composer across action remounts and rejects competing starts', async () => {
  const user = userEvent.setup()
  vi.mocked(getImportGenerationOptions).mockResolvedValue(options)
  const showAction = renderImport()
  await user.click(screen.getByRole('button', { name: 'Import document' }))
  const limit = await screen.findByDisplayValue('97')
  await user.clear(limit)
  await user.type(limit, '42')
  await user.upload(screen.getByLabelText('Source file'), new File(['Synthetic'], 'selected.txt'))
  fireEvent.click(screen.getByTestId('competing-open'))
  showAction(false)
  showAction(true)
  expect(screen.getByDisplayValue('42')).toBeVisible()
  expect(screen.getByText('selected.txt')).toBeVisible()
  expect(getImportGenerationOptions).toHaveBeenCalledTimes(1)
  expect(importDocument).not.toHaveBeenCalled()
})

it('ignores settings from a closed composer after a different one opens', async () => {
  const user = userEvent.setup()
  let resolve!: (value: typeof options) => void
  vi.mocked(getImportGenerationOptions).mockReturnValueOnce(new Promise((done) => { resolve = done }))
    .mockResolvedValueOnce({ ...options, default_max_duration_minutes: 19 })
  renderImport()
  const open = () => user.click(screen.getByRole('button', { name: 'Import document' }))
  await open()
  await user.click(screen.getByRole('button', { name: 'Cancel' }))
  await open()
  expect(await screen.findByDisplayValue('19')).toBeVisible()
  await act(async () => resolve(options))
  expect(screen.getByDisplayValue('19')).toBeVisible()
})
