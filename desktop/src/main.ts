import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { lstat, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { basename, dirname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { app, BrowserWindow, dialog, ipcMain, Menu, safeStorage, screen, shell, type MenuItemConstructorOptions,
  type BrowserWindowConstructorOptions, type IpcMainEvent, type IpcMainInvokeEvent } from 'electron'

import { BackendProcess, isStateId, type BackendOptions, type ConfigurationIssue } from './backend-process'
import { permitsIpc, permitsRequest, sessionHeader, type RendererBoundary } from './boundary'
import { channels, closeReasons, type CloseAction, type CloseReason, type CloseReport, type DocumentMenuState, type MenuAction, type ScriptHistoryState } from './channels'
import { CredentialStore, validCredential } from './credential-store'
import { prepareConfigurationFile } from './config-file'
import { checkForUpdates } from './updates'
import { Diagnostics } from './diagnostics'

const bundledRoot = resolve(__dirname, '..')
const repositoryRoot = resolve(bundledRoot, '..')
const setupPath = join(bundledRoot, 'setup', 'index.html')
const setupUrl = pathToFileURL(setupPath).href
const windowTitle = `NARRAVANT v${app.getVersion()}`
const localDevelopment = !app.isPackaged
const qaId: unknown = app.isPackaged
  ? JSON.parse(readFileSync(join(bundledRoot, 'package.json'), 'utf8')).narravantQaId
  : undefined
if (qaId !== undefined && (typeof qaId !== 'string' || !/^[a-f0-9]{12}$/.test(qaId))) {
  throw new Error('Invalid packaging QA identity')
}
const testRoot = localDevelopment ? process.env.NARRAVANT_DESKTOP_DEV_PROFILE : undefined
const profile = testRoot ? resolve(testRoot) : join(app.getPath('appData'), qaId ? `narravant-qa-${qaId}` : 'narravant')
mkdirSync(profile, { recursive: true })
app.setPath('userData', profile)
app.setAppUserModelId(qaId ? `io.narravant.qa.${qaId}` : 'io.narravant.desktop')

const workspaceRoot = join(profile, 'workspace')
const diagnostics = new Diagnostics(profile, app.getVersion(), localDevelopment, join(bundledRoot, 'setup', 'logging.json'))
const currentWorkspacePath = join(workspaceRoot, 'current.json')
const credentials = new CredentialStore(join(profile, 'secrets', 'gemini.enc'), {
  available: async () => {
    if (process.platform === 'linux' &&
        ['basic_text', 'unknown'].includes(safeStorage.getSelectedStorageBackend())) return false
    return safeStorage.isAsyncEncryptionAvailable()
  },
  encrypt: key => safeStorage.encryptStringAsync(key),
  decrypt: async data => {
    const result = await safeStorage.decryptStringAsync(data)
    return result.shouldReEncrypt ? (await safeStorage.decryptStringAsync(data)).result : result.result
  },
})

let work: BrowserWindow | undefined
let setup: BrowserWindow | undefined
let settingsWindow: BrowserWindow | undefined
let settingsUrl: string | undefined
let desktopLocale: 'en' | 'ja' = 'en'
const emptyDocumentMenu: DocumentMenuState = { save: false, shorten: false, exportable: false, removable: false }
let documentMenu = emptyDocumentMenu
let scriptHistory: ScriptHistoryState | null = null
let backend: BackendProcess | undefined
let startup: Promise<void> | undefined
let closeFlow: Promise<void> | undefined
let configurationFlow: Promise<boolean> | undefined
let quitting = false
const pendingReplies = new Map<string, (report: unknown) => void>()

function runtimeOptions(): BackendOptions {
  const resourceRoot = app.isPackaged ? process.resourcesPath : repositoryRoot
  const backendDir = join(resourceRoot, 'backend')
  const appVersion = readFileSync(join(resourceRoot, 'VERSION'), 'utf8').trim()
  if (appVersion !== app.getVersion()) throw new Error('VERSION_MISMATCH')
  const windows = process.platform === 'win32'
  const devPython = join(backendDir, '.venv', windows ? 'Scripts' : 'bin', windows ? 'python.exe' : 'python')
  const command = localDevelopment ? devPython : join(resourceRoot, 'sidecar', windows ? 'narravant-sidecar.exe' : 'narravant-sidecar')
  return {
    command, args: localDevelopment ? ['-m', 'narravant.desktop_runtime'] : [],
    appVersion, workspaceRoot,
    assetsDir: localDevelopment ? join(resourceRoot, 'frontend', 'dist') : join(resourceRoot, 'frontend'),
    configDir: backendDir,
    onTaskFailure: frame => diagnostics.taskFailure(frame),
  }
}

function makeWindow(width: number, height: number, closeApp = true, options: BrowserWindowConstructorOptions = {}): BrowserWindow {
  const window = new BrowserWindow({
    title: windowTitle, width, height, show: false,
    icon: join(bundledRoot, 'setup', 'icon.png'),
    ...options,
    webPreferences: {
      partition: `narravant-${randomUUID()}`, preload: join(__dirname, 'preload.js'), sandbox: true,
      contextIsolation: true, nodeIntegration: false, webviewTag: false, devTools: false,
    },
  })
  window.on('page-title-updated', event => event.preventDefault())
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  window.webContents.session.setPermissionCheckHandler(() => false)
  window.webContents.session.setPermissionRequestHandler((_contents, _permission, reply) => reply(false))
  window.webContents.session.on('will-download', event => event.preventDefault())
  window.webContents.on('will-frame-navigate', event => {
    if (!event.isMainFrame) event.preventDefault()
  })
  window.webContents.on('will-attach-webview', event => event.preventDefault())
  window.webContents.on('render-process-gone', () => { if (!quitting && !window.isDestroyed()) diagnostics.lifecycle('renderer_exited') })
  window.on('close', event => {
    if (closeApp && !quitting) { event.preventDefault(); askToQuit() }
  })
  return window
}

async function showSetup(code: string, issue?: ConfigurationIssue): Promise<void> {
  if (!setup || setup.isDestroyed()) {
    const window = makeWindow(560, 440)
    setup = window
    if (process.platform !== 'darwin') window.removeMenu()
    window.webContents.on('will-navigate', event => event.preventDefault())
    window.webContents.on('will-redirect', event => event.preventDefault())
    await window.loadFile(setupPath)
    if (window.isDestroyed() || quitting) return
    window.show()
  }
  if (!setup.isDestroyed()) setup.webContents.send(channels.setupStatus, code, issue)
}

async function showSettings(): Promise<void> {
  if (!work || work.isDestroyed() || !backend?.available || !backend.origin || quitting || closeFlow) return
  if (settingsWindow && !settingsWindow.isDestroyed()) {
    settingsWindow.focus()
    return
  }
  const url = new URL('/analysis/new', backend.origin)
  url.search = new URLSearchParams({ desktopSettings: '1', lang: desktopLocale }).toString()
  const exact = url.href
  const window = makeWindow(600, 560, false, { parent: work, modal: true, frame: false, resizable: false })
  settingsWindow = window
  if (scriptHistory) refreshApplicationMenu()
  settingsUrl = exact
  if (process.platform !== 'darwin') window.removeMenu()
  window.once('closed', () => {
    if (settingsWindow === window) {
      settingsWindow = undefined
      if (scriptHistory) refreshApplicationMenu()
      settingsUrl = undefined
    }
  })
  try {
    await attachLocalRenderer(window, backend, url.origin, exact)
    await window.loadURL(exact)
    if (!window.isDestroyed() && !quitting) window.show()
  } catch {
    if (!window.isDestroyed()) window.destroy()
  }
}

async function attachLocalRenderer(window: BrowserWindow, sidecar: BackendProcess, origin: string, exact?: string): Promise<void> {
  const owner = window.webContents.id
  const boundary = { origin, owner }
  await window.webContents.session.setProxy({ mode: 'direct' })
  const requests = window.webContents.session.webRequest
  const filter = { urls: ['http://*/*', 'https://*/*', 'ws://*/*', 'wss://*/*'] }
  const permits = (details: Parameters<typeof permitsRequest>[1]) => {
    if (!sidecar.available || !permitsRequest(boundary, details)) return false
    if (!exact) return true
    const { pathname } = new URL(details.url)
    return details.url === exact || pathname.startsWith('/assets/') || pathname === '/favicon.svg'
  }
  requests.onBeforeRequest(filter, (details, reply) => reply({ cancel: !permits(details) }))
  requests.onBeforeSendHeaders(filter, (details, reply) => {
    if (!permits(details)) { reply({ cancel: true }); return }
    const headers = Object.fromEntries(
      Object.entries(details.requestHeaders).filter(([key]) => key.toLowerCase() !== sessionHeader.toLowerCase()),
    )
    headers[sessionHeader] = sidecar.token
    reply({ requestHeaders: headers })
  })
  requests.onCompleted(filter, details => { if (permits(details)) diagnostics.request(details.url, details.statusCode) })
  requests.onErrorOccurred(filter, details => { if (permits(details)) diagnostics.request(details.url) })
  const canNavigate = (url: string) => exact ? url === exact
    : permitsIpc(owner, url, boundary) && !new URL(url).searchParams.has('desktopSettings')
  window.webContents.on('will-navigate', event => { if (!canNavigate(event.url)) event.preventDefault() })
  window.webContents.on('will-redirect', event => { if (!canNavigate(event.url)) event.preventDefault() })
}

async function showWorkbench(origin: string, sidecar: BackendProcess): Promise<void> {
  const { workArea: area, scaleFactor } = screen.getPrimaryDisplay()
  // Fractional scaling can round the native window frame outward.
  const roundingAllowance = Number.isInteger(scaleFactor) ? 0 : 4
  const width = Math.max(1, Math.min(1600, area.width) - roundingAllowance)
  const height = Math.max(1, Math.min(960, area.height) - roundingAllowance)
  const bounds = {
    x: area.x + Math.floor((area.width - width) / 2),
    y: area.y + Math.floor((area.height - height) / 2),
    width,
    height,
  }
  const window = makeWindow(width, height, true, { ...bounds, fullscreenable: false })
  work = window
  scriptHistory = null
  window.webContents.on('context-menu', (_event, params) => {
    if (window !== work || !scriptHistory || !params.isEditable || settingsWindow || closeFlow) return
    Menu.buildFromTemplate(editCommands(params.editFlags)).popup({ window })
  })
  documentMenu = emptyDocumentMenu
  refreshApplicationMenu()
  await attachLocalRenderer(window, sidecar, origin)
  await window.loadURL(`${origin}/analysis/new?lang=${desktopLocale}`)
  if (quitting || window.isDestroyed()) return
  if (!sidecar.available) throw new Error('SIDECAR_EXITED')
  // Apply the position again after Chromium has initialized its scaled frame.
  if (roundingAllowance) window.setBounds(bounds)
  window.show()
  setup?.destroy()
  setup = undefined
}

function start(): Promise<void> {
  startup ??= (async () => {
    if (setup && !setup.isDestroyed()) await showSetup('STARTING')
    if (quitting) return
    diagnostics.lifecycle('workspace_starting')
    try {
      const options = runtimeOptions()
      if (!existsSync(options.command)) throw new Error('SIDECAR_UNAVAILABLE')
      const credential = await credentials.load()
      if (quitting) return
      options.geminiKey = credential.status === 'configured' ? credential.key : undefined
      backend = new BackendProcess(options)
      const origin = await backend.start(() => {
        diagnostics.lifecycle('workspace_exited')
        void showSetup('SIDECAR_EXITED')
      })
      if (!quitting) {
        await showWorkbench(origin, backend)
        diagnostics.lifecycle('workspace_ready')
        if (credential.status === 'unreadable' || credential.status === 'unavailable') {
          await showSettings()
        }
      }
    } catch (error) {
      const code = diagnostics.startupFailure(error)
      try {
        await backend?.stop()
      } catch {
        diagnostics.lifecycle('workspace_stop_failed')
        await showSetup('SIDECAR_STOP_FAILED')
        return
      }
      work?.destroy()
      work = undefined
      await showSetup(code, backend?.configurationIssue)
    }
  })().finally(() => { startup = undefined })
  return startup
}

function senderAllowed(event: IpcMainEvent | IpcMainInvokeEvent, boundary: RendererBoundary): boolean {
  const frame = event.senderFrame
  return Boolean(frame && frame === event.sender.mainFrame && permitsIpc(event.sender.id, frame.url, boundary))
}

function fromWorkbench(event: IpcMainEvent | IpcMainInvokeEvent): boolean {
  return Boolean(work && !work.isDestroyed() && senderAllowed(event, {
    owner: work.webContents.id, origin: backend?.origin,
  }))
}

function workspaceIsOpen(): boolean {
  return Boolean(backend?.available && work && !work.isDestroyed())
}

function fromSpecificWindow(
  event: IpcMainInvokeEvent, window: BrowserWindow | undefined, url: string | undefined,
): boolean {
  return Boolean(url && window && !window.isDestroyed() && senderAllowed(event, { owner: window.webContents.id, setupUrl: url }))
}

async function currentConfigurationDirectory(): Promise<string | null> {
  try {
    const states = join(workspaceRoot, 'states')
    for (const directory of [profile, workspaceRoot, states]) {
      if (!(await lstat(directory)).isDirectory()) return null
    }
    if (!(await lstat(currentWorkspacePath)).isFile()) return null
    const { state_id: id } = JSON.parse(await readFile(currentWorkspacePath, 'utf8'))
    if (!isStateId(id)) return null
    const directory = join(states, id)
    return (await lstat(directory)).isDirectory() ? directory : null
  } catch {
    return null
  }
}

async function openConfigurationDirectory(): Promise<boolean> {
  try {
    const directory = await currentConfigurationDirectory()
    if (!directory) return false
    const configPath = join(directory, 'config.yaml')
    const defaults = await readFile(join(runtimeOptions().configDir, 'config.yaml'), 'utf8')
    await prepareConfigurationFile(configPath, defaults)
    return await shell.openPath(directory) === ''
  } catch {
    return false
  }
}

function askRenderer(action: CloseAction): Promise<unknown> {
  return new Promise(resolveReply => {
    if (!work || work.isDestroyed()) { resolveReply(false); return }
    const id = randomUUID()
    const timer = setTimeout(() => {
      pendingReplies.delete(id)
      resolveReply(false)
    }, action === 'inspect' ? 2_000 : 15_000)
    pendingReplies.set(id, report => { clearTimeout(timer); resolveReply(report) })
    try {
      work.webContents.send(channels.closeRequest, id, action)
    } catch {
      pendingReplies.delete(id)
      clearTimeout(timer)
      resolveReply(false)
    }
  })
}

function isCloseReport(value: unknown): value is CloseReport {
  if (!value || typeof value !== 'object') return false
  const report = value as CloseReport
  return typeof report.canSave === 'boolean' && Array.isArray(report.reasons) &&
    report.reasons.length <= closeReasons.length && report.reasons.every(reason => closeReasons.includes(reason))
}

async function confirmClose(window: BrowserWindow, restarting = false): Promise<boolean> {
  const report = await askRenderer('inspect')
  if (!isCloseReport(report)) return false
  if (!report.reasons.length) return true
  const ja = desktopLocale === 'ja'
  const names: Record<CloseReason, [string, string]> = {
    draft: ['Unsaved edits', '未保存の編集'],
    importResult: ['An import result has not been applied', '未適用の取り込み結果'],
    importRunning: ['An import is running', '実行中の取り込み'],
    voice: ['A temporary voice assignment', '仮の声の割当'],
    playback: ['Audio is playing', '音声を再生中'],
    busy: ['An operation is still running', '実行中の処理'],
  }
  const canSave = report.canSave && backend?.available
  const labels = restarting
    ? ja ? ['作業を続ける', '保存して再起動', '破棄して再起動'] : ['Keep working', 'Save and restart', 'Discard and restart']
    : ja ? ['作業を続ける', '保存して終了', '破棄して終了'] : ['Keep working', 'Save and quit', 'Discard and quit']
  const actions = canSave ? labels : [labels[0]!, labels[2]!]
  const { response } = await dialog.showMessageBox(window, {
    type: 'warning', message: restarting
      ? ja ? 'NARRAVANT を再起動しますか？' : 'Restart NARRAVANT?'
      : ja ? 'NARRAVANT を終了しますか？' : 'Quit NARRAVANT?',
    detail: report.reasons.map(reason => names[reason][ja ? 1 : 0]).join('\n'),
    buttons: actions, defaultId: 0, cancelId: 0, noLink: true,
  })
  if (response === 0) return false
  if (!backend?.available) return true
  return await askRenderer(canSave && response === 1 ? 'save' : 'discard') === true
}

function askToQuit(): void {
  closeFlow ??= (async () => {
    if (work && !work.isDestroyed() && !await confirmClose(work)) return
    quitting = true
    try {
      await credentials.whenIdle()
      await backend?.stop()
      diagnostics.lifecycle('app_stopped')
      await diagnostics.flush(750)
      app.quit()
    } catch {
      quitting = false
      diagnostics.lifecycle('workspace_stop_failed')
      await showSetup('SIDECAR_STOP_FAILED')
    }
  })().finally(() => { closeFlow = undefined })
}

function removeMacApplication(): void {
  const window = work ?? setup
  if (process.platform !== 'darwin' || !app.isPackaged || !window || window.isDestroyed() ||
      startup || closeFlow || quitting) return
  closeFlow = (async () => {
    const bundle = resolve(bundledRoot, '../../..')
    if (!bundle.endsWith('.app') || !process.execPath.startsWith(join(bundle, 'Contents', 'MacOS') + '/')) return
    const { response } = await dialog.showMessageBox(window, {
      type: 'warning',
      message: localize('Move NARRAVANT to the Trash?', 'NARRAVANT をゴミ箱に移しますか？'),
      detail: localize(
        `You can also move saved works, settings and the locally stored key to the Trash.\n${profile}`,
        `保存した作品、設定、端末に保存したキーもゴミ箱に移せます。\n${profile}`,
      ),
      buttons: [
        localize('Cancel', 'キャンセル'),
        localize('Keep saved data', '保存データを残す'),
        localize('Move saved data to Trash', '保存データもゴミ箱に移す'),
      ],
      defaultId: 1, cancelId: 0, noLink: true,
    })
    if (response === 0 || (window === work && !await confirmClose(window))) return
    let appRemoved = false
    try {
      await credentials.whenIdle()
      if (response === 2 && !(await lstat(profile)).isDirectory()) throw new Error('Invalid data directory')
      await backend?.stop()
      await diagnostics.flush(750)
      await shell.trashItem(bundle)
      appRemoved = true
      if (response === 2) await shell.trashItem(profile)
    } catch {
      await dialog.showMessageBox(window, {
        type: 'error',
        message: appRemoved
          ? localize('The app was removed. Saved data could not be moved.', 'アプリは削除しました。保存データは移動できませんでした。')
          : localize('NARRAVANT could not be removed.', 'NARRAVANT を削除できませんでした。'),
        detail: appRemoved ? profile : bundle,
      })
    }
    if (appRemoved) {
      quitting = true
      app.quit()
    } else if (backend && !backend.available) {
      work?.destroy()
      work = undefined
      await start()
    }
  })().finally(() => { closeFlow = undefined })
}

let checkingUpdates = false

async function showUpdateCheck() {
  if (checkingUpdates || !work || !workspaceIsOpen() || settingsWindow || closeFlow) return
  const parent = work
  checkingUpdates = true
  try {
    const current = app.getVersion()
    const result = await checkForUpdates(current, process.platform, process.arch)
    if (parent.isDestroyed() || work !== parent || closeFlow) return
    if (result.status !== 'available') {
      const messages = {
        current: localize('No newer stable release is available.', 'お使いの版は最新です。'),
        empty: localize('No stable release was found.', '公開済みの安定版が見つかりません。'),
        failed: localize('Could not check GitHub Releases. Try again later.', 'GitHub Releases に接続できません。しばらくしてから再度お試しください。'),
      }
      await dialog.showMessageBox(parent, { message: messages[result.status], detail: 'NARRAVANT ' + current })
      return
    }
    const buttons = [localize('Close', '閉じる'), localize('Release notes', 'リリースノート')]
    if (result.download) buttons.push(localize('Download from GitHub', 'GitHub からダウンロード'))
    const { response } = await dialog.showMessageBox(parent, {
      message: localize(`NARRAVANT ${result.version} is available`, `NARRAVANT ${result.version} が利用できます`),
      detail: localize(
        `Installed version ${current}. This release is from GitHub and may differ from itch.io. After a data upgrade, older versions may no longer open your library.`,
        `現在は ${current} です。GitHub 版は itch.io 版と異なる場合があります。保存データの更新後は旧版で起動できなくなることがあります。`,
      ) + (result.download ? '' : localize(' No matching download for this computer.', ' この環境用の配布物は見つかりません。')),
      buttons, defaultId: 0, cancelId: 0,
    })
    const url = response === 1 ? result.notes : response === 2 ? result.download : undefined
    if (url) await shell.openExternal(url)
  } catch {
    dialog.showErrorBox('NARRAVANT', localize('Could not show the update.', '更新情報を開けませんでした。'))
  } finally {
    checkingUpdates = false
  }
}

function editCommands(flags?: Electron.EditFlags): MenuItemConstructorOptions[] {
  const historyCommand = (action: 'undo' | 'redo', label: string, accelerator: string): MenuItemConstructorOptions => {
    if (!scriptHistory || settingsWindow) return { role: action, label }
    return {
      label, accelerator, enabled: scriptHistory[action],
      click: () => {
        if (workspaceIsOpen() && !settingsWindow && !closeFlow && scriptHistory?.[action]) {
          work?.webContents.send(channels.menuAction, action)
        }
      },
    }
  }
  return [
    historyCommand('undo', localize('Undo', '元に戻す'), 'CmdOrCtrl+Z'),
    historyCommand('redo', localize('Redo', 'やり直す'), process.platform === 'win32' ? 'Ctrl+Y' : 'CmdOrCtrl+Shift+Z'),
    { type: 'separator' },
    { role: 'cut', label: localize('Cut', '切り取り'), enabled: flags?.canCut ?? true },
    { role: 'copy', label: localize('Copy', 'コピー'), enabled: flags?.canCopy ?? true },
    { role: 'paste', label: localize('Paste', '貼り付け'), enabled: flags?.canPaste ?? true },
    { role: 'selectAll', label: localize('Select All', 'すべて選択'), enabled: flags?.canSelectAll ?? true },
  ]
}

function createApplicationMenu(): Menu {
  const mac = process.platform === 'darwin'
  const command = (action: MenuAction) => {
    if (workspaceIsOpen() && work && !settingsWindow && !closeFlow) work.webContents.send(channels.menuAction, action)
  }
  const documentCommand = (id: 'save' | 'shorten' | 'export' | 'delete', label: string, enabled: boolean,
    accelerator?: string): MenuItemConstructorOptions => ({
    id, label, enabled, accelerator, click: () => { if (enabled) command(id) },
  })
  const language = (locale: 'en' | 'ja') => {
    if (!workspaceIsOpen() || settingsWindow || closeFlow) return
    desktopLocale = locale
    refreshApplicationMenu()
    command(locale)
  }
  const openHelpPage = (url: string) => () => {
    void shell.openExternal(url).catch(() => dialog.showErrorBox('NARRAVANT', localize(
      'Could not open the web page.', 'Web ページを開けませんでした。',
    )))
  }
  const settings: MenuItemConstructorOptions = {
    label: localize('Settings…', '設定…'), accelerator: 'CmdOrCtrl+,',
    click: () => { if (workspaceIsOpen()) void showSettings() },
  }
  const template: MenuItemConstructorOptions[] = []
  if (mac) {
    template.push({
      label: 'NARRAVANT', submenu: [
        settings, { type: 'separator' },
        ...(app.isPackaged ? [{
          label: localize('Uninstall NARRAVANT…', 'NARRAVANT をアンインストール…'),
          click: removeMacApplication,
        }, { type: 'separator' } as const] : []),
        { role: 'hide', label: localize('Hide NARRAVANT', 'NARRAVANT を隠す') },
        { role: 'quit', label: localize('Quit NARRAVANT', 'NARRAVANT を終了') },
      ],
    })
  }
  template.push(
    {
      id: 'file', label: localize('File', 'ファイル'),
      submenu: [
        { label: localize('Import…', '取り込み…'), accelerator: 'CmdOrCtrl+O', click: () => command('import') },
        { type: 'separator' },
        documentCommand('save', localize('Save', '保存'), documentMenu.save, 'CmdOrCtrl+S'),
        documentCommand('shorten', localize('Shorten…', '短縮…'), documentMenu.shorten, 'CmdOrCtrl+Shift+K'),
        documentCommand('export', localize('Export…', '書き出し…'), documentMenu.exportable, 'CmdOrCtrl+Shift+E'),
        documentCommand('delete', localize('Delete work…', '作品を削除…'), documentMenu.removable),
        { type: 'separator' },
        ...(mac ? [{ role: 'close', label: localize('Close', '閉じる') } as const] :
          [settings, { type: 'separator' } as const, { role: 'quit', label: localize('Exit', '終了') } as const]),
      ],
    },
    {
      id: 'edit', label: localize('Edit', '編集'), submenu: [
        ...editCommands(),
        { type: 'separator' },
        { label: localize('Manage Voices…', '声を管理…'), accelerator: 'CmdOrCtrl+Shift+M', click: () => command('voices') },
      ],
    },
    {
      id: 'view', label: localize('View', '表示'), submenu: [
        { label: localize('Language', '言語'), submenu: [
          { id: 'locale-en', label: 'English', type: 'radio', checked: desktopLocale === 'en', click: () => language('en') },
          { id: 'locale-ja', label: '日本語', type: 'radio', checked: desktopLocale === 'ja', click: () => language('ja') },
        ] },
        { type: 'separator' },
        { role: 'zoomIn', label: localize('Zoom In', '拡大') },
        { role: 'zoomOut', label: localize('Zoom Out', '縮小') },
        { role: 'resetZoom', label: localize('Reset Zoom', 'ズームのリセット') },
      ],
    },
  )
  template.push({ label: localize('Window', 'ウィンドウ'), submenu: [
    { role: 'minimize', label: localize('Minimize', '最小化') },
    mac ? { role: 'zoom', label: localize('Zoom', '拡大／元に戻す') } : {
      label: localize('Maximize / Restore', '最大化／元に戻す'),
      click: (_item, window) => {
        if (!window) return
        if (window.isMaximized()) window.unmaximize()
        else window.maximize()
      },
    },
  ] })
  template.push({ id: 'help', label: localize('Help', 'ヘルプ'), role: 'help', submenu: [
    { label: 'GitHub…', click: openHelpPage('https://github.com/irioka/narravant') },
    { label: localize('View Releases…', 'リリース情報…'), click: openHelpPage('https://github.com/irioka/narravant/releases') },
    { label: localize('Support Development…', '開発を支援…'), click: openHelpPage('https://github.com/sponsors/irioka') },
    { type: 'separator' },
    { label: localize('Online Help (English)', 'オンラインヘルプ（日本語）'), click: openHelpPage(localize('https://irioka.github.io/narravant/en/', 'https://irioka.github.io/narravant/ja/')) },
    { label: localize('Check for Updates', 'アップデートを確認'), click: () => { void showUpdateCheck() } },
    { type: 'separator' },
    { id: 'log-folder', label: localize('Open Log Folder…', 'ログフォルダーを開く…'), click: () => {
      void openLogDirectory().then(opened => {
        if (!opened) dialog.showErrorBox('NARRAVANT', localize('Could not open the log folder.', 'ログフォルダーを開けませんでした。'))
      })
    } },
    { id: 'detailed-logging', label: diagnostics.detailedConfigured
      ? localize('Detailed Logs (enabled in logging.json)', '詳細ログを記録（logging.json で有効）')
      : localize('Detailed Logs for This Session', 'この起動中だけ詳細ログを記録'),
      type: 'checkbox', checked: diagnostics.detailed, enabled: !diagnostics.detailedConfigured,
      click: item => diagnostics.setDetailed(item.checked) },
    { type: 'separator' },
    { label: localize('About NARRAVANT…', 'NARRAVANT について…'), click: () => command('about') },
  ] })
  return Menu.buildFromTemplate(template)
}

function refreshApplicationMenu(): void {
  if (process.platform === 'darwin') Menu.setApplicationMenu(createApplicationMenu())
  else if (work && !work.isDestroyed()) work.setMenu(createApplicationMenu())
}

async function openLogDirectory(): Promise<boolean> {
  const directory = await diagnostics.openDirectory()
  return directory ? await shell.openPath(directory).then(error => error === '', () => false) : false
}

ipcMain.handle(channels.openLogDirectory, event =>
  fromSpecificWindow(event, setup, setupUrl) ? openLogDirectory() : false)

ipcMain.handle(channels.scriptHistory, (event, payload: unknown) => {
  if (!fromWorkbench(event)) return
  if (payload === null) {
    if (!scriptHistory) return
    scriptHistory = null
  } else {
    if (!payload || typeof payload !== 'object') return
    const { undo, redo } = payload as Partial<ScriptHistoryState>
    if (typeof undo !== 'boolean' || typeof redo !== 'boolean') return
    if (scriptHistory?.undo === undo && scriptHistory.redo === redo) return
    scriptHistory = { undo, redo }
  }
  refreshApplicationMenu()
})

ipcMain.handle(channels.documentMenu, (event, payload: unknown) => {
  if (!fromWorkbench(event) || !payload || typeof payload !== 'object') return
  const { save, shorten, exportable, removable } = payload as Partial<DocumentMenuState>
  if (typeof save !== 'boolean' || typeof shorten !== 'boolean' || typeof exportable !== 'boolean' || typeof removable !== 'boolean') return
  if (save === documentMenu.save && shorten === documentMenu.shorten && exportable === documentMenu.exportable &&
      removable === documentMenu.removable) return
  documentMenu = { save, shorten, exportable, removable }
  refreshApplicationMenu()
})

ipcMain.handle(channels.aboutInfo, async event => {
  if (!fromWorkbench(event)) return null
  const configDirectory = await currentConfigurationDirectory()
  return {
    configurationFile: configDirectory ? join(configDirectory, 'config.yaml') : null,
    applicationFolder: app.isPackaged && process.platform === 'darwin' ? resolve(bundledRoot, '../../..') : dirname(process.execPath),
  }
})

ipcMain.handle(channels.setupRetry, async event => {
  if (!fromSpecificWindow(event, setup, setupUrl) || startup || closeFlow || quitting) return false
  let accepted = false
  closeFlow = (async () => {
    if (work && !work.isDestroyed()) {
      if (backend?.available || !await confirmClose(work)) return
      await backend?.stop()
      work.destroy()
      work = undefined
    }
    await credentials.whenIdle()
    accepted = true
    await start()
  })().finally(() => { closeFlow = undefined })
  await closeFlow
  return accepted
})
ipcMain.handle(channels.openSettings, event => fromWorkbench(event) ? showSettings() : undefined)
ipcMain.handle(channels.closeSettings, event => {
  if (fromSpecificWindow(event, settingsWindow, settingsUrl)) settingsWindow?.close()
})
ipcMain.handle(channels.credentialStatus, event =>
  fromSpecificWindow(event, settingsWindow, settingsUrl) ? credentials.current : { status: 'unavailable' })
ipcMain.handle(channels.effectiveModels, event => {
  if (!fromSpecificWindow(event, settingsWindow, settingsUrl)) return null
  return backend?.effectiveModels().catch(() => null) ?? null
})
ipcMain.handle(channels.openConfigDirectory, event => {
  if (startup || closeFlow ||
    (!fromSpecificWindow(event, settingsWindow, settingsUrl) && !fromSpecificWindow(event, setup, setupUrl))) return false
  configurationFlow ??= openConfigurationDirectory().finally(() => { configurationFlow = undefined })
  return configurationFlow
})

async function changeCredential(key: string | null) {
  if (!backend?.available || startup || closeFlow || quitting) return { code: 'CREDENTIAL_UNAVAILABLE' }
  try {
    const status = await credentials.change(key, backend)
    if (work && !work.isDestroyed()) {
      work.webContents.send(channels.menuAction, key === null ? 'voiceKeyCleared' : 'voiceKeySet')
    }
    return status
  } catch (error) {
    const code = error instanceof Error ? error.message : ''
    return { code: ['CREDENTIAL_INVALID', 'CREDENTIAL_UNAVAILABLE', 'CREDENTIAL_SAVE_FAILED',
      'CREDENTIAL_RECOVERY_REQUIRED'].includes(code) ? code : 'CREDENTIAL_SAVE_FAILED' }
  }
}

ipcMain.handle(channels.credentialSet, (event, key: unknown) => {
  if (!fromSpecificWindow(event, settingsWindow, settingsUrl)) return { code: 'CREDENTIAL_UNAVAILABLE' }
  return validCredential(key) ? changeCredential(key) : { code: 'CREDENTIAL_INVALID' }
})
ipcMain.handle(channels.credentialClear, event =>
  fromSpecificWindow(event, settingsWindow, settingsUrl) ? changeCredential(null) : { code: 'CREDENTIAL_UNAVAILABLE' })
ipcMain.handle(channels.restartWorkspace, async event => {
  if (!fromSpecificWindow(event, settingsWindow, settingsUrl) || startup || closeFlow || !work || quitting) return false
  const window = work
  let accepted = false
  closeFlow = (async () => {
    await configurationFlow
    if (!await confirmClose(window, true)) return
    await credentials.whenIdle()
    await showSetup('STARTING')
    try {
      await backend?.stop()
    } catch {
      diagnostics.lifecycle('workspace_stop_failed')
      await showSetup('SIDECAR_STOP_FAILED')
      return
    }
    accepted = true
    settingsWindow?.destroy()
    window.destroy()
    work = undefined
    await start()
  })().finally(() => { closeFlow = undefined })
  await closeFlow
  return accepted
})

function localize(en: string, ja: string): string {
  return desktopLocale === 'ja' ? ja : en
}

ipcMain.on(channels.closeReply, (event, id: unknown, report: unknown) => {
  if (typeof id !== 'string' || !fromWorkbench(event)) return
  const reply = pendingReplies.get(id)
  pendingReplies.delete(id)
  reply?.(report)
})
ipcMain.handle(channels.exportDocument, async (event, filename: unknown, format: unknown, content: unknown) => {
  if (!fromWorkbench(event) || !work || typeof filename !== 'string' || typeof content !== 'string' ||
    (format !== 'fountain' && format !== 'json') || filename.length > 220 || content.length > 64 * 1024 * 1024 ||
    /[/\\:\u0000-\u001f]/.test(filename) || !filename.toLowerCase().endsWith('.' + format)) return 'failed'
  const selected = await dialog.showSaveDialog(work, {
    defaultPath: basename(filename), filters: [{ name: format === 'json' ? 'Native JSON' : 'Fountain', extensions: [format] }],
  })
  const destination = selected.filePath
  if (selected.canceled || !destination) return 'cancelled'
  const temporary = join(dirname(destination), `.narravant-${randomUUID()}.tmp`)
  try {
    await writeFile(temporary, content, { encoding: 'utf8', flag: 'wx' })
    await rename(temporary, destination)
    return 'saved'
  } catch {
    await unlink(temporary).catch(() => undefined)
    return 'failed'
  }
})

function focus(): void {
  const window = setup ?? work
  if (window && !window.isDestroyed()) {
    if (window.isMinimized()) window.restore()
    window.show()
    window.focus()
  }
}

if (!app.requestSingleInstanceLock()) {
  app.exit(0)
} else {
  app.on('second-instance', focus)
  app.on('activate', focus)
  app.on('before-quit', event => {
    if (!quitting) { event.preventDefault(); askToQuit() }
  })
  void app.whenReady().then(() => {
    diagnostics.lifecycle('app_started')
    refreshApplicationMenu()
    void diagnostics.flush().then(() => {
      if (diagnostics.detailedConfigured) refreshApplicationMenu()
    })
    return start()
  })
}
