import { describe, expect, it, vi } from 'vitest'

import { reanalyzeEmotionArc, reanalyzeImportDraftEmotionArc, shortenDocument } from './documents'

describe('reanalyzeEmotionArc', () => {
  const acceptedResponse = () => new Response(JSON.stringify({
    task_id: 'synthetic-task',
    task_type: 'emotion_arc_reanalysis',
    status: 'queued',
  }), { status: 202, headers: { 'Content-Type': 'application/json' } })

  it('sends the current editor Fountain as an optional request body', async () => {
    const fetcher = vi.fn().mockResolvedValue(acceptedResponse())
    const sourceFountain = 'INT. SYNTHETIC ROOM - DAY\n\n@ALICE\nSynthetic line.'

    await reanalyzeEmotionArc('synthetic-document', sourceFountain, fetcher)

    expect(fetcher).toHaveBeenCalledWith(
      '/api/v1/documents/synthetic-document/emotion-arc/reanalyze',
      expect.objectContaining({
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_fountain: sourceFountain }),
      }),
    )
  })

  it('preserves body-free requests for existing callers', async () => {
    const fetcher = vi.fn().mockResolvedValue(acceptedResponse())

    await reanalyzeEmotionArc('synthetic-document', undefined, fetcher)

    expect(fetcher).toHaveBeenCalledWith(
      '/api/v1/documents/synthetic-document/emotion-arc/reanalyze',
      expect.objectContaining({ method: 'POST' }),
    )
    expect(fetcher.mock.calls[0][1]).not.toHaveProperty('body')
  })
})

describe('reanalyzeImportDraftEmotionArc', () => {
  it('sends the edited import draft Fountain to its owner-scoped reanalysis endpoint', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      task_id: 'synthetic-task', task_type: 'emotion_arc_reanalysis', status: 'queued',
    }), { status: 202, headers: { 'Content-Type': 'application/json' } }))
    const sourceFountain = 'INT. SYNTHETIC IMPORT - NIGHT\n\n@ALICE\nSynthetic line.'

    await reanalyzeImportDraftEmotionArc('synthetic-import-task', sourceFountain, fetcher)

    expect(fetcher).toHaveBeenCalledWith(
      '/api/v1/documents/import/synthetic-import-task/emotion-arc/reanalyze',
      expect.objectContaining({
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_fountain: sourceFountain }),
      }),
    )
  })
})

it('posts the captured current script as UTF-8 with the selected shortening parameters', async () => {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({
    task_id: 'synthetic-shortening', task_type: 'document_shortening', status: 'queued',
  }), { status: 202, headers: { 'Content-Type': 'application/json' } }))
  const fountain = 'INT. 合成 #1#\n\n@ミナ\n「到着しました」'
  await shortenDocument(
    { sourceKey: 'local-only', title: 'Original', sourceFountain: fountain, sourceLanguage: 'ja' },
    { targetDurationMinutes: 15, instructions: 'Keep the ending.' },
    fetcher,
  )
  const [url, request] = fetcher.mock.calls[0]
  expect(url).toBe('/api/v1/documents/shorten')
  const form = request?.body as FormData
  expect([...form.keys()].sort()).toEqual(['file', 'instructions', 'source_language', 'source_title', 'target_duration_minutes'])
  expect(form.get('source_language')).toBe('ja')
  expect(form.get('source_title')).toBe('Original')
  expect(form.get('target_duration_minutes')).toBe('15')
  expect(form.get('instructions')).toBe('Keep the ending.')
  const file = form.get('file') as File
  expect(file.name).toBe('shortened.fountain')
  expect(await file.text()).toBe(fountain)
})
