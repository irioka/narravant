import { expect, it, vi } from 'vitest'
import { getDroppedImportFile, parseDurationMinutes } from './generation-input'

it.each(['', '1.0', '1.5', '+5', '1_0', ' 12 ', '6\n', '012', '1e1', '１２', '0', '1441'])(
  'rejects noncanonical duration %j',
  (text) => expect(parseDurationMinutes(text, 1, 1440)).toBeUndefined(),
)

it.each([1, 150, 1440])('accepts canonical duration %s', (value) => {
  expect(parseDurationMinutes(String(value), 1, 1440)).toBe(value)
})

it('checks entry types synchronously and never reads dropped file contents', () => {
  const file = new File(['Synthetic'], 'source.txt')
  const text = vi.spyOn(file, 'text')
  const buffer = vi.spyOn(file, 'arrayBuffer')
  const fileEntry = { isFile: true, isDirectory: false }
  const directory = { isFile: false, isDirectory: true }
  const getEntry = vi.fn().mockReturnValue(fileEntry)
  const item = { kind: 'file', webkitGetAsEntry: getEntry }
  const drop = (items: object[], files: File[] = [file]) => ({ items, files } as unknown as DataTransfer)
  expect(getDroppedImportFile(drop([item]))).toEqual({ file })
  expect(getEntry).toHaveBeenCalledTimes(1)
  expect(getDroppedImportFile(drop([{ ...item, webkitGetAsEntry: () => directory }], []))).toEqual({
    error: 'dropDirectory',
  })
  expect(getDroppedImportFile(drop([item, item], [file, file]))).toEqual({ error: 'dropSingleFile' })
  expect(getDroppedImportFile(drop([{ kind: 'string' }], []))).toEqual({ error: 'dropSingleFile' })
  expect(getDroppedImportFile(drop([{ kind: 'file' }]))).toEqual({ error: 'dropUsePicker' })
  expect(getDroppedImportFile(drop([{ ...item, webkitGetAsEntry: () => null }]))).toEqual({ error: 'dropUsePicker' })
  expect(text).not.toHaveBeenCalled()
  expect(buffer).not.toHaveBeenCalled()
})

it('applies the shared shortening-title whitespace rules including U+FEFF', async () => {
  const { normalizeShorteningTitle } = await import('./generation-input')
  expect(normalizeShorteningTitle('\ufeff\u00a0' + '😀'.repeat(200) + '\u3000\ufeff')).toBe('😀'.repeat(200))
  expect(normalizeShorteningTitle('😀'.repeat(201))).toBeUndefined()
  expect(normalizeShorteningTitle('\ufeff\u00a0')).toBe('')
  expect(normalizeShorteningTitle('a\ufeffb')).toBe('a\ufeffb')
  expect(normalizeShorteningTitle('\u180e')).toBe('\u180e')
  for (const invalid of ['\ta', 'a\n', 'a\0b', 'a\u2028b', 'a\u2029b']) {
    expect(normalizeShorteningTitle(invalid)).toBeUndefined()
  }
})
