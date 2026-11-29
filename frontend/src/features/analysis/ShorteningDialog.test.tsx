import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { getImportGenerationOptions, importDocument, shortenDocument } from '@/api/documents'
import { cancelTask, streamTaskProgress } from '@/api/tasks'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { ImportSessionProvider, useImportSession } from './ImportSessionProvider'
import { ShortenAction } from './ShortenAction'
import { testImportOptions } from './import-test-helpers'

vi.mock('@/api/documents', () => ({
  getImportGenerationOptions: vi.fn(),
  importDocument: vi.fn(),
  shortenDocument: vi.fn(),
  discardImportDraft: vi.fn(),
}))
vi.mock('@/api/tasks', () => ({ streamTaskProgress: vi.fn(), cancelTask: vi.fn() }))
afterEach(() => { cleanup(); vi.resetAllMocks() })

const original = 'INT. ROOM #1#\n\n@MAYA\nOriginal source.'
function setup(title: string, sourceFountain = original) {
  vi.mocked(getImportGenerationOptions).mockResolvedValue(testImportOptions)
  const runtime = createLocaleRuntime({ initialLocale: 'en' })
  let current!: ReturnType<typeof useImportSession>
  function Expose() {
    const session = useImportSession()
    return <button type="button" onClick={() => { current = session }}>Capture session</button>
  }
  function view(fountain: string, label: string) {
    return (
      <LocaleProvider runtime={runtime}>
        <TooltipProvider>
          <ImportSessionProvider>
            <ShortenAction sourceKey="current" sourceFountain={fountain} title={label} />
            <Expose />
          </ImportSessionProvider>
        </TooltipProvider>
      </LocaleProvider>
    )
  }
  const mounted = render(view(sourceFountain, title))
  return {
    setDocument: (fountain: string, label: string) => mounted.rerender(view(fountain, label)),
    actions: () => {
      fireEvent.click(screen.getByText('Capture session'))
      return current.actions
    },
  }
}

it('snapshots the current unsaved script and reserves the generation slot before the 202', async () => {
  const user = userEvent.setup()
  let accept!: (value: Awaited<ReturnType<typeof shortenDocument>>) => void
  vi.mocked(shortenDocument).mockImplementation(() => new Promise((resolve) => { accept = resolve }))
  vi.mocked(streamTaskProgress).mockImplementation(() => new Promise(() => {}))
  vi.mocked(cancelTask).mockResolvedValue({ task_id: 'shorten-1', status: 'cancel_requested' })
  const { actions, setDocument } = setup('\ufeff\u00a0 Current title \ufeff')
  const api = actions()
  await user.click(screen.getByRole('button', { name: 'Generate shortened edition' }))
  const duration = screen.getByRole('textbox', { name: 'Target duration (minutes)' })
  expect(duration).toHaveValue('')
  expect(screen.queryByText(/^Current script:/)).toBeNull()
  expect(screen.getByRole('button', { name: 'Generate' })).toBeDisabled()
  expect(screen.queryByText(/new unsaved document/)).toBeNull()
  await user.type(duration, '5')
  await user.type(screen.getByRole('textbox', { name: 'Instructions (optional)' }), 'Keep the ending.')
  setDocument('Different source after opening', 'Different title')
  act(() => {
    api.openImport()
    api.openShortening({ sourceKey: 'other', title: 'Other', sourceFountain: 'Other' })
  })
  expect(getImportGenerationOptions).toHaveBeenCalledTimes(1)
  expect(screen.getByRole('textbox', { name: 'Instructions (optional)' })).toHaveValue('Keep the ending.')
  const form = screen.getByRole('button', { name: 'Generate' }).closest('form')!
  act(() => {
    fireEvent.submit(form)
    fireEvent.submit(form)
    api.openImport()
    api.openShortening({ sourceKey: 'other', title: 'Other', sourceFountain: 'Other' })
    void api.start(new File(['Other'], 'other.txt'))
    api.askCancel()
    void api.confirmCancel()
  })
  expect(shortenDocument).toHaveBeenCalledExactlyOnceWith(
    { sourceKey: 'current', title: 'Current title', sourceFountain: original },
    { targetDurationMinutes: 5, instructions: 'Keep the ending.' },
  )
  expect(getImportGenerationOptions).toHaveBeenCalledTimes(1)
  expect(importDocument).not.toHaveBeenCalled()
  expect(cancelTask).not.toHaveBeenCalled()
  await act(async () => accept({ task_id: 'shorten-1', task_type: 'document_shortening', status: 'queued' }))
  await waitFor(() => expect(cancelTask).toHaveBeenCalledExactlyOnceWith('shorten-1'))
})

it.each(['Title\t with a tab', 'a'.repeat(201)])('hides an invalid title and closes without uploading', async (title) => {
  const user = userEvent.setup()
  setup(title)
  await user.click(screen.getByRole('button', { name: 'Generate shortened edition' }))
  await screen.findByText('Use a single-line title with at most 200 characters.')
  await user.type(screen.getByRole('textbox', { name: 'Target duration (minutes)' }), '1')
  expect(screen.getByRole('button', { name: 'Generate' })).toBeDisabled()
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(shortenDocument).not.toHaveBeenCalled()
})

it('uses the default title for ECMAScript whitespace and counts instructions as code points', async () => {
  const user = userEvent.setup()
  vi.mocked(shortenDocument).mockResolvedValue({ task_id: 'shorten-1', task_type: 'document_shortening', status: 'queued' })
  setup('\ufeff\u3000')
  await user.click(screen.getByRole('button', { name: 'Generate shortened edition' }))
  const button = screen.getByRole('button', { name: 'Generate' })
  await user.type(screen.getByRole('textbox', { name: 'Target duration (minutes)' }), '1')
  const instructions = screen.getByRole('textbox', { name: 'Instructions (optional)' })
  fireEvent.change(instructions, { target: { value: '😀'.repeat(4000) } })
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.change(instructions, { target: { value: '😀'.repeat(4001) } })
  expect(button).toBeDisabled()
  fireEvent.change(instructions, { target: { value: '' } })
  await user.click(button)
  expect(shortenDocument).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ title: expect.stringMatching(/\S/) }),
    { targetDurationMinutes: 1, instructions: '' },
  )
})

it('reconnects a shortening task with its cursor and protects its pending result', async () => {
  const user = userEvent.setup()
  vi.mocked(shortenDocument).mockResolvedValue({ task_id: 'shorten-id', task_type: 'document_shortening', status: 'queued' })
  let disconnect!: (error: Error) => void
  vi.mocked(streamTaskProgress)
    .mockImplementationOnce((_id, _callbacks, _fetcher, _signal, cursor) => {
      cursor!.lastEventId = '7'
      return new Promise((_resolve, reject) => { disconnect = reject })
    })
    .mockImplementation(() => new Promise(() => {}))
  const context = setup('Synthetic')
  await user.click(screen.getByRole('button', { name: 'Generate shortened edition' }))
  await user.type(screen.getByRole('textbox', { name: 'Target duration (minutes)' }), '8')
  await user.click(screen.getByRole('button', { name: 'Generate' }))
  await waitFor(() => expect(streamTaskProgress).toHaveBeenCalledTimes(1))
  const api = context.actions()
  await act(async () => disconnect(new Error('Synthetic connection stopped')))
  act(() => { void api.reconnect() })
  const first = vi.mocked(streamTaskProgress).mock.calls[0]
  const second = vi.mocked(streamTaskProgress).mock.calls[1]
  expect(second[4]).toBe(first[4])
  expect(second[4]?.lastEventId).toBe('7')
  act(() => first[1].onError?.({ code: 'IMPORT_FAILED', retryable: false, message: 'Synthetic old stream' }))
  act(() => second[1].onCompleted?.({ import_draft: { document_id: 'new-draft' } } as never))
  act(() => {
    api.openImport()
    api.openShortening({ sourceKey: 'other', title: 'Other', sourceFountain: 'Synthetic' })
  })
  expect(getImportGenerationOptions).toHaveBeenCalledTimes(1)
  expect(shortenDocument).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByRole('button', { name: 'Generate shortened edition' })).toBeDisabled()
})
