import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { ImportSessionProvider } from './ImportSessionProvider'
import { ShortenAction } from './ShortenAction'

vi.mock('@/api/documents', () => ({
  getImportGenerationOptions: vi.fn(),
  importDocument: vi.fn(),
  shortenDocument: vi.fn(),
  discardImportDraft: vi.fn(),
}))
afterEach(cleanup)

it('offers shortening only when the document has source text', () => {
  const runtime = createLocaleRuntime({ initialLocale: 'ja' })
  const view = (sourceFountain: string) => (
    <LocaleProvider runtime={runtime}>
      <TooltipProvider>
        <ImportSessionProvider>
          <ShortenAction sourceKey="selected-version" sourceFountain={sourceFountain} title="Synthetic" />
        </ImportSessionProvider>
      </TooltipProvider>
    </LocaleProvider>
  )
  const { rerender } = render(view('  \n'))
  expect(screen.queryByRole('button', { name: '短縮版を生成' })).toBeNull()
  rerender(view('INT. ROOM #1#\n\nSynthetic current text.'))
  expect(screen.getByRole('button', { name: '短縮版を生成' })).toBeEnabled()
})
