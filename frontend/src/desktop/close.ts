import { useEffect } from 'react'

type Reason = 'draft' | 'importResult' | 'importRunning' | 'voice' | 'playback' | 'busy'
type CloseAction = 'inspect' | 'save' | 'discard'
type CloseReport = { reasons: Reason[]; canSave: boolean }
type CloseHandler = () => boolean | Promise<boolean>
type MenuAction = 'voiceKeySet' | 'voiceKeyCleared' | 'undo' | 'redo' | 'import' | 'save' | 'shorten' | 'export' | 'delete' | 'voices' | 'about' | 'en' | 'ja'
export type DesktopAboutInfo = { configurationFile: string | null; applicationFolder: string }

declare global {
  interface Window {
    narravantDesktop?: {
      openSettings: () => Promise<void>
      setScriptHistory?: (state: { undo: boolean; redo: boolean } | null) => void
      setDocumentMenu?: (state: { save: boolean; shorten: boolean; exportable: boolean; removable: boolean }) => Promise<void>
      getAboutInfo?: () => Promise<DesktopAboutInfo | null>
      onMenuAction?: (callback: (action: MenuAction) => void) => () => void
      exportDocument: (filename: string, format: 'fountain' | 'json', content: string) =>
        Promise<'saved' | 'failed' | 'cancelled'>
      onCloseRequest: (callback: (action: CloseAction) => Promise<CloseReport | boolean>) => () => void
    }
  }
}

type Guard = { reason: Reason; save?: CloseHandler; discard?: CloseHandler }
const guards = new Set<Guard>()

export function useDesktopCloseGuard(reason?: Reason, save?: CloseHandler, discard?: CloseHandler) {
  useEffect(() => {
    if (!reason || !window.narravantDesktop) return
    const guard = { reason, save, discard }
    guards.add(guard)
    return () => { guards.delete(guard) }
  }, [reason, save, discard])
}

export function useDesktopCloseBridge() {
  useEffect(() => window.narravantDesktop?.onCloseRequest(async action => {
    const active = [...guards]
    const canSave = active.length === 1 && Boolean(active[0]?.save)
    if (action === 'inspect') return { reasons: [...new Set(active.map(guard => guard.reason))], canSave }
    if (action === 'save') return canSave && await active[0]!.save!()
    // Keep playback and its current position if cleanup of a temporary result fails.
    const discardOrder = [...active.filter(guard => guard.reason !== 'playback'),
      ...active.filter(guard => guard.reason === 'playback')]
    for (const guard of discardOrder) {
      if (guard.discard && !await guard.discard()) return false
    }
    return true
  }), [])
}
