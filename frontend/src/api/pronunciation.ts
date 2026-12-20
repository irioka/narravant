import { z } from 'zod'
import { apiRequest } from './client'
import type { DocumentDetail } from './contracts'
import { GenerateDictionaryApiV1PronunciationDictionariesGenerationsPostResponse, GetDocumentDetailApiV1DocumentsDocIdGetResponse, ResolveDictionaryApiV1PronunciationDictionariesResolvePostResponse } from './generated/contracts'

export type ReadingDictionary = NonNullable<DocumentDetail['pronunciation_dictionary']>
export type ReadingEntry = NonNullable<ReadingDictionary['entries']>[number]
export type DictionaryContext = { type: 'document'; document_id: string } | { type: 'import'; import_task_id: string }
export const emptyReadingDictionary = (): ReadingDictionary => ({ schema_version: 1, initialization: 'not_started', entries: [] })
export function normalizeReadingDictionary(value?: ReadingDictionary): ReadingDictionary & { entries: ReadingEntry[] } {
  const result = readingDictionarySchema.safeParse({ schema_version: value?.schema_version ?? 1, initialization: value?.initialization ?? 'not_started', entries: [] })
  const dictionary = result.success && result.data ? result.data : emptyReadingDictionary()
  const entries: ReadingEntry[] = []
  const ids = new Set<string>()
  const keys = new Set<string>()
  for (const item of Array.isArray(value?.entries) ? value.entries.slice(0, 500) : []) {
    const parsed = readingDictionarySchema.safeParse({ ...dictionary, entries: [item] })
    const entry = parsed.success && parsed.data?.entries?.[0]
    if (!entry || !validReadingEntry(entry)) continue
    const key = JSON.stringify([entry.language_code, entry.surface])
    if (ids.has(entry.id) || keys.has(key)) continue
    ids.add(entry.id)
    keys.add(key)
    entries.push(entry)
  }
  return { ...dictionary, entries: structuredClone(entries) }
}
const resolutionSchema = ResolveDictionaryApiV1PronunciationDictionariesResolvePostResponse
export type ReadingResolution = z.infer<typeof resolutionSchema>
export function resolveDictionary(context: DictionaryContext, source_fountain: string, pronunciation_dictionary: ReadingDictionary, signal?: AbortSignal, source_language?: DocumentDetail['source_language']) {
  return apiRequest('/api/v1/pronunciation-dictionaries/resolve', resolutionSchema, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ context, source_fountain, pronunciation_dictionary, source_language }), signal })
}
export function generateDictionary(context: DictionaryContext, source_fountain: string, pronunciation_dictionary: ReadingDictionary, signal?: AbortSignal, source_language?: DocumentDetail['source_language']) {
  return apiRequest('/api/v1/pronunciation-dictionaries/generations', GenerateDictionaryApiV1PronunciationDictionariesGenerationsPostResponse, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ context, source_fountain, pronunciation_dictionary, source_language }), signal })
}

export function validReadingEntry(entry: ReadingEntry): boolean {
  const textSafe = (value: string) => Array.from(value).length > 0 && Array.from(value).length <= 80 && !/[\p{C}[\]()|]/u.test(value)
  if (!textSafe(entry.surface) || !/[\p{L}\p{N}]/u.test(entry.surface)) return false
  if (entry.reading !== null && !textSafe(entry.reading)) return false
  if (entry.language_code === 'ja-JP') return entry.reading_format === 'kana' && (entry.reading === null || (/^[ぁ-ゖァ-ヺー・ ]+$/.test(entry.reading) && /[ぁ-ゖァ-ヺ]/.test(entry.reading)))
  if (entry.reading_format === 'kana') return false
  if (entry.reading === null) return true
  return entry.reading_format === 'letter_spelling' ? /^[A-Za-z](?: [A-Za-z])*$/.test(entry.reading) : /^[A-Za-z '-]+$/.test(entry.reading) && /[A-Za-z]/.test(entry.reading)
}

export const readingDictionarySchema = GetDocumentDetailApiV1DocumentsDocIdGetResponse.shape.pronunciation_dictionary
