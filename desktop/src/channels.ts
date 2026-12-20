export const channels = {
  setupStatus: 'narravant:setup-status',
  setupRetry: 'narravant:setup-retry',
  openLogDirectory: 'narravant:open-log-directory',
  menuAction: 'narravant:menu-action',
  documentMenu: 'narravant:document-menu',
  scriptHistory: 'narravant:script-history',
  aboutInfo: 'narravant:about-info',
  openSettings: 'narravant:open-settings',
  closeSettings: 'narravant:close-settings',
  credentialStatus: 'narravant:credential-status',
  credentialSet: 'narravant:credential-set',
  credentialClear: 'narravant:credential-clear',
  effectiveModels: 'narravant:effective-models',
  openConfigDirectory: 'narravant:open-config-directory',
  restartWorkspace: 'narravant:restart-workspace',
  closeRequest: 'narravant:close-request',
  closeReply: 'narravant:close-reply',
  exportDocument: 'narravant:export-document',
} as const

export type MenuAction = 'voiceKeySet' | 'voiceKeyCleared' | 'undo' | 'redo' | 'import' | 'save' | 'shorten' | 'export' | 'delete' | 'voices' | 'about' | 'en' | 'ja'
export type ScriptHistoryState = { undo: boolean; redo: boolean }
export type DocumentMenuState = { save: boolean; shorten: boolean; exportable: boolean; removable: boolean }

export const closeReasons = ['draft', 'importResult', 'importRunning', 'voice', 'playback', 'busy'] as const
export type CloseReason = typeof closeReasons[number]
export type CloseAction = 'inspect' | 'save' | 'discard'
export type CloseReport = { reasons: CloseReason[]; canSave: boolean }
