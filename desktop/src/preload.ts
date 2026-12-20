import { contextBridge, ipcRenderer, type IpcRendererEvent } from 'electron'
import type { ConfigurationIssue } from './backend-process'
import type { CloseAction, CloseReport, DocumentMenuState, MenuAction, ScriptHistoryState } from './channels'

// A sandboxed preload may require Electron, but cannot require local modules.
if (location.protocol === 'file:') {
  contextBridge.exposeInMainWorld('narravantSetup', {
    retry: () => ipcRenderer.invoke('narravant:setup-retry'),
    openLogDirectory: () => ipcRenderer.invoke('narravant:open-log-directory'),
    openConfigDirectory: () => ipcRenderer.invoke('narravant:open-config-directory'),
    onStatus: (callback: (code: string, issue?: ConfigurationIssue) => void) => {
      const listener = (_event: IpcRendererEvent, code: string, issue?: ConfigurationIssue) => callback(code, issue)
      ipcRenderer.on('narravant:setup-status', listener)
      return () => ipcRenderer.removeListener('narravant:setup-status', listener)
    },
  })
} else if (location.pathname === '/analysis/new' && new URLSearchParams(location.search).get('desktopSettings') === '1') {
  contextBridge.exposeInMainWorld('narravantSettings', {
    closeSettings: () => ipcRenderer.invoke('narravant:close-settings'),
    getCredentialStatus: () => ipcRenderer.invoke('narravant:credential-status'),
    setGeminiKey: (value: string) => ipcRenderer.invoke('narravant:credential-set', value),
    clearGeminiKey: () => ipcRenderer.invoke('narravant:credential-clear'),
    getEffectiveModels: () => ipcRenderer.invoke('narravant:effective-models'),
    openConfigDirectory: () => ipcRenderer.invoke('narravant:open-config-directory'),
    restartWorkspace: () => ipcRenderer.invoke('narravant:restart-workspace'),
  })
} else {
  const menuListeners = new Set<(action: MenuAction) => void>()
  let pendingLanguage: 'en' | 'ja' | undefined
  ipcRenderer.on('narravant:menu-action', (_event: IpcRendererEvent, action: MenuAction) => {
    if (menuListeners.size === 0 && (action === 'en' || action === 'ja')) pendingLanguage = action
    for (const callback of menuListeners) callback(action)
  })
  contextBridge.exposeInMainWorld('narravantDesktop', {
    openSettings: () => ipcRenderer.invoke('narravant:open-settings'),
    setScriptHistory: (state: ScriptHistoryState | null) => { void ipcRenderer.invoke('narravant:script-history', state) },
    setDocumentMenu: (state: DocumentMenuState) => ipcRenderer.invoke('narravant:document-menu', state),
    getAboutInfo: () => ipcRenderer.invoke('narravant:about-info'),
    onMenuAction: (callback: (action: MenuAction) => void) => {
      menuListeners.add(callback)
      if (pendingLanguage) {
        const language = pendingLanguage
        pendingLanguage = undefined
        callback(language)
      }
      return () => { menuListeners.delete(callback) }
    },
    exportDocument: (filename: string, format: 'fountain' | 'json', content: string) =>
      ipcRenderer.invoke('narravant:export-document', filename, format, content),
    onCloseRequest: (callback: (action: CloseAction) => Promise<CloseReport | boolean>) => {
      const listener = async (_event: IpcRendererEvent, id: string, action: CloseAction) => {
        let result: CloseReport | boolean = false
        try { result = await callback(action) } catch { /* An incomplete close request retains the window. */ }
        ipcRenderer.send('narravant:close-reply', id, result)
      }
      ipcRenderer.on('narravant:close-request', listener)
      return () => ipcRenderer.removeListener('narravant:close-request', listener)
    },
  })
}
