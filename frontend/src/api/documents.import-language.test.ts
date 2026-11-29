import { expect, it, vi } from 'vitest'
import { importDocument } from './documents'

it('Importはlocaleを追加せずfileだけを送る', async () => {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(
    JSON.stringify({ task_id: 'synthetic-import', status: 'queued', task_type: 'document_import' }),
    { status: 202, headers: { 'Content-Type': 'application/json' } },
  ))
  await importDocument(new File(['Synthetic story.'], 'synthetic.txt'), fetcher)
  const [, options] = fetcher.mock.calls[0]
  const body = options?.body
  expect(body).toBeInstanceOf(FormData)
  expect([...(body as FormData).keys()]).toEqual(['file'])
  const headers = options?.headers as Record<string, string> | undefined
  expect(headers?.['Accept-Language']).toBeUndefined()
  expect(headers?.['Content-Language']).toBeUndefined()
  expect(options?.headers).toEqual({ Accept: 'application/json' })
})

it('sends a supplied duration as the sole additional import field', async () => {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(
    JSON.stringify({ task_id: 'synthetic-import', status: 'queued', task_type: 'document_import' }),
    { status: 202, headers: { 'Content-Type': 'application/json' } },
  ))
  await importDocument(new File(['Synthetic story.'], 'synthetic.txt'), fetcher, { maxDurationMinutes: 15 })
  const body = fetcher.mock.calls[0][1]?.body as FormData
  expect([...body.keys()]).toEqual(['file', 'max_duration_minutes'])
  expect(body.get('max_duration_minutes')).toBe('15')
})

it.each(['', '\t\n\u3000\ufeff', ' Keep this line.\n'])('omits blank instructions and preserves nonblank input %j', async (instructions) => {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(
    JSON.stringify({ task_id: 'synthetic-import', status: 'queued', task_type: 'document_import' }),
    { status: 202, headers: { 'Content-Type': 'application/json' } },
  ))
  await importDocument(new File(['Synthetic story.'], 'synthetic.txt'), fetcher, { instructions })
  const body = fetcher.mock.calls[0][1]?.body as FormData
  expect([...body.keys()]).toEqual(instructions.trim() ? ['file', 'instructions'] : ['file'])
  expect(body.get('instructions')).toBe(instructions.trim() ? instructions : null)
})
