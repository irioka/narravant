import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { createLocaleRuntime, LocaleProvider } from '@/i18n/LocaleProvider'
import { DesktopSettings } from './DesktopSettings'

afterEach(() => {
  cleanup()
  delete window.narravantSettings
})

it('masks the saved key at its real length and only submits the newly typed value', async () => {
  const replacement = 'SYNTHETIC-REPLACEMENT'
  const setGeminiKey = vi.fn().mockResolvedValue({ status: 'configured', length: replacement.length })
  const clearGeminiKey = vi.fn().mockResolvedValue({ status: 'missing' })
  window.narravantSettings = {
    getCredentialStatus: vi.fn().mockResolvedValue({ status: 'configured', length: 39 }),
    getEffectiveModels: vi.fn().mockResolvedValue(null),
    setGeminiKey, clearGeminiKey, closeSettings: vi.fn(), openConfigDirectory: vi.fn(), restartWorkspace: vi.fn(),
  }
  render(<LocaleProvider runtime={createLocaleRuntime({ initialLocale: 'ja' })}><DesktopSettings /></LocaleProvider>)

  const input = screen.getByLabelText('Gemini API キー')
  const save = screen.getByRole('button', { name: 'キーを保存' })
  const remove = screen.getByRole('button', { name: 'キーを削除' })
  await waitFor(() => expect(input).toHaveAttribute('placeholder', '●'.repeat(39)))
  expect(input).toHaveValue('')
  expect(save).toBeDisabled()
  expect(remove).toBeEnabled()
  expect(screen.queryByText('キーは保存済みです。')).not.toBeInTheDocument()

  fireEvent.change(input, { target: { value: replacement } })
  fireEvent.click(save)
  await waitFor(() => expect(setGeminiKey).toHaveBeenCalledWith(replacement))
  await waitFor(() => expect(input).toHaveAttribute('placeholder', '●'.repeat(replacement.length)))
  await waitFor(() => expect(remove).toBeEnabled())
  expect(input).toHaveValue('')

  fireEvent.click(remove)
  await waitFor(() => expect(input).not.toHaveAttribute('placeholder'))
  expect(remove).toBeDisabled()
  expect(clearGeminiKey).toHaveBeenCalledOnce()
})
