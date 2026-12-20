import type { z } from 'zod'
import type { DocumentDetail } from '@/api/contracts'
import type { GetImportGenerationOptionsApiV1DocumentsImportOptionsGetResponse } from '@/api/generated/contracts'

export type ImportGenerationOptions = z.infer<typeof GetImportGenerationOptionsApiV1DocumentsImportOptionsGetResponse>
export type GenerationOperation = 'import' | 'shorten'
export type ShorteningSnapshot = Readonly<{ sourceKey: string; title: string; sourceFountain: string; sourceLanguage?: DocumentDetail['source_language'] }>

export type GenerationDefaults =
  | { status: 'loading' | 'error' }
  | { status: 'ready'; options: ImportGenerationOptions }

interface ComposerInput {
  id: string
  limitText: string
  instructions: string
  defaults: GenerationDefaults
}

export type ImportComposer = ComposerInput & {
  kind: 'import'
  file?: File
  limitEdited: boolean
}

export type ShorteningComposer = ComposerInput & {
  kind: 'shorten'
  snapshot: ShorteningSnapshot
}

export type GenerationComposer = ImportComposer | ShorteningComposer
export type ComposerPatch =
  | { kind: 'import'; file?: File; limitText?: string; instructions?: string }
  | { kind: 'shorten'; limitText?: string; instructions?: string }

export const IMPORT_FILE_ACCEPT = '.fountain,.txt,.pdf,.fdx,.json'

export function isJsonImportFile(file?: File): boolean {
  return file?.name.toLowerCase().endsWith('.json') ?? false
}

export function parseDurationMinutes(text: string, min: number, max: number): number | undefined {
  if (!/^[1-9][0-9]{0,3}$/.test(text) || text.trim() !== text) return undefined
  const value = Number(text)
  return value >= min && value <= max ? value : undefined
}

export function importFileProblem(file: File, maxUploadBytes?: number) {
  if (!/\.(fountain|txt|pdf|fdx|json)$/i.test(file.name)) return 'UNSUPPORTED_MEDIA_TYPE'
  if (file.size === 0) return 'EMPTY_FILE'
  if (maxUploadBytes !== undefined && file.size > maxUploadBytes) return 'FILE_TOO_LARGE'
}

type EntryItem = DataTransferItem & { getAsEntry?: () => FileSystemEntry | null }
export type DroppedImportFile =
  | { file: File }
  | { error: 'dropSingleFile' | 'dropDirectory' | 'dropUsePicker' }

export function getDroppedImportFile(data: DataTransfer): DroppedImportFile {
  const item = data.items[0] as EntryItem | undefined
  if (data.items.length !== 1 || item?.kind !== 'file') {
    return { error: 'dropSingleFile' }
  }
  const entry = item.getAsEntry?.() ?? item.webkitGetAsEntry?.()
  if (entry?.isDirectory) return { error: 'dropDirectory' }
  if (!entry?.isFile) return { error: 'dropUsePicker' }
  const file = data.files.length === 1 ? data.files[0] : undefined
  return file ? { file } : { error: 'dropSingleFile' }
}

const TITLE_MAX_CHARACTERS = 200
const SHORTENING_TITLE_FORBIDDEN = /[\p{Cc}\p{Zl}\p{Zp}]/u

export function normalizeShorteningTitle(title: string): string | undefined {
  if (SHORTENING_TITLE_FORBIDDEN.test(title)) return undefined
  // ECMAScript trim, including U+FEFF, matches the backend title whitespace contract.
  const trimmed = title.trim()
  return Array.from(trimmed).length <= TITLE_MAX_CHARACTERS ? trimmed : undefined
}

export function generationInstructionsValid(instructions: string, maxCharacters: number): boolean {
  return Array.from(instructions).length <= maxCharacters && !/\p{Cc}/u.test(instructions.replace(/[\t\r\n]/g, ''))
}

export function shorteningSourceProblem(source: string, options: ImportGenerationOptions) {
  if (!source.trim()) return 'emptySource'
  if (Array.from(source).length > options.max_source_characters
    || new TextEncoder().encode(source).byteLength > options.max_upload_bytes) return 'sourceTooLarge'
}
