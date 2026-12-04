import { render, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { useDesktopCloseBridge, useDesktopCloseGuard } from './close'

afterEach(() => { delete window.narravantDesktop })

it('reports each kind of unfinished work and runs handlers only after explicit consent', async () => {
  const save = vi.fn(() => true)
  const discardResult = vi.fn(() => true)
  const discardVoice = vi.fn(() => true)
  const stop = vi.fn(() => true)
  const bridge = vi.fn<NonNullable<Window['narravantDesktop']>['onCloseRequest']>(() => () => undefined)
  window.narravantDesktop = { onCloseRequest: bridge, exportDocument: vi.fn(), openSettings: vi.fn() }
  function Workbench({ all }: { all: boolean }) {
    useDesktopCloseBridge()
    useDesktopCloseGuard('draft', save)
    useDesktopCloseGuard(all ? 'importResult' : undefined, undefined, discardResult)
    useDesktopCloseGuard(all ? 'voice' : undefined, undefined, discardVoice)
    useDesktopCloseGuard(all ? 'playback' : undefined, undefined, stop)
    return null
  }
  const screen = render(<Workbench all />)
  await waitFor(() => expect(bridge).toHaveBeenCalledTimes(1))
  const [reply] = bridge.mock.calls[0]
  expect(await reply('inspect')).toEqual({ reasons: ['draft', 'importResult', 'voice', 'playback'], canSave: false })
  expect(await reply('save')).toBe(false)
  expect(save).not.toHaveBeenCalled()
  expect(discardResult).not.toHaveBeenCalled()
  expect(discardVoice).not.toHaveBeenCalled()
  expect(stop).not.toHaveBeenCalled()
  expect(await reply('discard')).toBe(true)
  expect(discardResult).toHaveBeenCalledOnce()
  expect(discardVoice).toHaveBeenCalledOnce()
  expect(stop).toHaveBeenCalledOnce()
  screen.rerender(<Workbench all={false} />)
  expect(await reply('inspect')).toEqual({ reasons: ['draft'], canSave: true })
  expect(await reply('save')).toBe(true)
  expect(save).toHaveBeenCalledOnce()
})
