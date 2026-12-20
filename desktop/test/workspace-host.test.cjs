const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { existsSync, readFileSync } = require('node:fs')
const { mkdir, mkdtemp, rm, symlink, writeFile } = require('node:fs/promises')
const Module = require('node:module')
const { tmpdir } = require('node:os')
const { dirname, join } = require('node:path')
const test = require('node:test')
const { pathToFileURL } = require('node:url')

const initial = '1'.repeat(32)
const origin = 'http://127.0.0.1:50001'

async function launch(t, {
  hasWorkspace = true, dialog, workArea = { x: 0, y: 0, width: 1920, height: 1040 }, scaleFactor = 1,
} = {}) {
  const directory = await mkdtemp(join(tmpdir(), 'narravant-host-'))
  let log
  t.after(async () => {
    await log?.flush()
    await rm(directory, { recursive: true, force: true })
  })
  const sidecar = process.platform === 'win32' ? 'narravant-sidecar.exe' : 'narravant-sidecar'
  const workspaceRoot = join(directory, 'narravant', 'workspace')
  const pointer = join(workspaceRoot, 'current.json')
  const state = () => existsSync(pointer) ? JSON.parse(readFileSync(pointer, 'utf8')).state_id : null
  await mkdir(join(directory, 'sidecar'))
  await mkdir(join(directory, 'backend'))
  await writeFile(join(directory, 'backend', 'config.yaml'), 'gemini:\n  model: bundled-model\n')
  await writeFile(join(directory, 'sidecar', sidecar), '')
  await writeFile(join(directory, 'VERSION'), '0.10.0\n')
  if (hasWorkspace) {
    await mkdir(workspaceRoot, { recursive: true })
    await writeFile(pointer, JSON.stringify({ state_id: initial }))
  }
  const handlers = new Map()
  const listeners = new Map()
  const windows = []
  const operations = []
  const openedPaths = []
  const openedLinks = []
  let startup
  let contextMenu
  let applicationMenu
  let backendOnline = false
  class Window extends EventEmitter {
    constructor(options) {
      super()
      this.options = options
      this.webContents = Object.assign(new EventEmitter(), {
        id: windows.length + 1,
        setWindowOpenHandler() {},
        mainFrame: {},
        session: Object.assign(new EventEmitter(), {
          setPermissionCheckHandler() {}, setPermissionRequestHandler() {}, async setProxy() {},
          webRequest: { onBeforeRequest() {}, onBeforeSendHeaders() {}, onCompleted() {}, onErrorOccurred() {} },
        }),
        send: (channel, id, action) => {
          if (channel === 'narravant:menu-action') operations.push(id)
          if (channel !== 'narravant:close-request') return
          operations.push(action)
          listeners.get('narravant:close-reply')(this.event(), id, { canSave: false, reasons: [] })
        },
      })
      windows.push(this)
    }
    removeMenu() { this.menu = null }
    setMenu(menu) { this.menu = menu }
    setBounds(bounds) { this.bounds = bounds }
    event() { return { sender: this.webContents, senderFrame: this.webContents.mainFrame } }
    async loadURL(url) { this.webContents.mainFrame.url = url }
    async loadFile(path, options) {
      await this.loadURL(pathToFileURL(path).href + (options ? '?mode=settings' : ''))
    }
    isDestroyed() { return Boolean(this.destroyed) }
    destroy() { this.destroyed = true; this.emit('closed') }
    show() {}
    hide() {}
    focus() {}
  }
  const Electron = {
    dialog,
    app: {
      isPackaged: true, getPath: () => directory, getVersion: () => '0.10.0', getLocale: () => 'ja-JP',
      setPath() {}, setAppUserModelId() {}, requestSingleInstanceLock: () => true, on() {},
      whenReady: () => ({ then(callback) { startup = callback() } }),
    },
    BrowserWindow: Window,
    screen: { getPrimaryDisplay: () => ({ workArea, scaleFactor }) },
    Menu: { buildFromTemplate: template => Object.assign(template, { popup() { contextMenu = template } }), setApplicationMenu(menu) { applicationMenu = menu } },
    shell: { async openPath(path) { openedPaths.push(path); return '' }, async openExternal(url) { openedLinks.push(url) } },
    ipcMain: { handle: (name, callback) => handlers.set(name, callback), on: (name, callback) => listeners.set(name, callback) },
    safeStorage: {
      getSelectedStorageBackend: () => 'test',
      isAsyncEncryptionAvailable: async () => true,
      encryptStringAsync: async () => Buffer.from('synthetic ciphertext'),
    },
  }
  const backendProcess = require('../dist/backend-process.js')
  const { Diagnostics } = require('../dist/diagnostics.js')
  const backend = {
    ...backendProcess,
    BackendProcess: class {
      origin = origin
      get available() { return backendOnline }
      async send({ type }) {
        return { credential_prepare: 'prepared', credential_apply: 'applied' }[type]
      }
      async start() {
        operations.push('start:' + state())
        assert.equal(backendOnline, false)
        if (!state()) {
          await mkdir(join(workspaceRoot, 'states', initial), { recursive: true })
          await writeFile(pointer, JSON.stringify({ state_id: initial }))
        }
        backendOnline = true
        return origin
      }
      async stop() {
        operations.push('stop')
        backendOnline = false
      }
    },
  }
  const resourcesPath = process.resourcesPath
  const load = Module._load
  const main = require.resolve('../dist/main.js')
  try {
    process.resourcesPath = directory
    Module._load = function (request, ...args) {
      if (request === 'electron') return Electron
      if (request === './backend-process') return backend
      if (request === './diagnostics') return { Diagnostics: class extends Diagnostics {
        constructor(...args) { super(...args); log = this }
      } }
      return load.call(this, request, ...args)
    }
    delete require.cache[main]
    require(main)
    await startup
    t.after(() => { process.resourcesPath = resourcesPath })
  } finally { Module._load = load }
  const work = windows.find(window => window.webContents.mainFrame.url.startsWith(origin))
  const startupWindows = windows.filter(window => !window.isDestroyed()).length
  if (work) await handlers.get('narravant:open-settings')(work.event())
  const trusted = windows.findLast(window => !window.isDestroyed() && window !== work)
  return { directory, operations, state, work, startupWindows, trusted, handlers, openedPaths, openedLinks,
    menu: () => work.menu ?? applicationMenu, contextMenu: () => contextMenu,
    configPath: join(workspaceRoot, 'states', initial, 'config.yaml') }
}

test('desktop menu follows the app language instead of the operating system language', async t => {
  const host = await launch(t)
  host.trusted.destroy()
  const view = () => host.menu().find(item => item.id === 'view')
  const file = () => host.menu().find(item => item.id === 'file')
  const language = id => view().submenu[0].submenu.find(item => item.id === id)
  assert.equal(file().label, 'File')
  language('locale-ja').click()
  assert.equal(file().label, 'ファイル')
  const help = host.menu().find(item => item.id === 'help').submenu
  help.find(item => item.label === 'オンラインヘルプ（日本語）').click()
  assert.equal(host.openedLinks.pop(), 'https://irioka.github.io/narravant/ja/')
  assert.equal(view().submenu.find(item => item.role === 'resetZoom').label, 'ズームのリセット')
  assert.equal(language('locale-ja').checked, true)
  language('locale-en').click()
  assert.equal(file().label, 'File')
  assert.equal(language('locale-en').checked, true)
  assert.equal(view().submenu.some(item => item.role === 'togglefullscreen'), false)
})

test('script history is scoped to the focused workbench editor and clipboard commands stay native', async t => {
  const host = await launch(t)
  const edit = () => host.menu().find(item => item.id === 'edit').submenu
  const setHistory = host.handlers.get('narravant:script-history')
  const state = { undo: true, redo: false }
  setHistory(host.trusted.event(), state)
  host.trusted.destroy()
  setHistory(host.work.event(), { undo: 'true', redo: false })
  assert.equal(edit()[0].role, 'undo')
  setHistory(host.work.event(), state)
  assert.equal(edit()[0].accelerator, 'CmdOrCtrl+Z')
  assert.equal(edit()[1].enabled, false)
  edit()[0].click()
  assert.equal(host.operations.at(-1), 'undo')
  host.work.webContents.emit('context-menu', {}, {
    isEditable: true, editFlags: { canCopy: true, canCut: true, canPaste: false, canSelectAll: true },
  })
  const popup = host.contextMenu()
  assert.equal(popup[0].label, 'Undo')
  assert.equal(popup.find(item => item.role === 'paste').enabled, false)
  assert.equal(popup.find(item => item.role === 'cut').enabled, true)
  setHistory(host.work.event(), null)
  assert.equal(edit()[0].role, 'undo')
  assert.equal(edit()[1].role, 'redo')
})

test('document commands and shortcuts respect document capabilities', async t => {
  const host = await launch(t)
  const file = () => host.menu().find(item => item.id === 'file').submenu
  const item = id => file().find(option => option.id === id)
  assert.equal(file().some(option => option.label === 'Select a work first'), false)
  assert.deepEqual(['save', 'shorten', 'export', 'delete'].map(id => item(id).enabled), [false, false, false, false])
  assert.equal(item('export').label, 'Export…')
  assert.deepEqual(['save', 'shorten', 'export'].map(id => item(id).accelerator), [
    'CmdOrCtrl+S', 'CmdOrCtrl+Shift+K', 'CmdOrCtrl+Shift+E',
  ])
  assert.equal(item('delete').accelerator, undefined)
  const setMenu = host.handlers.get('narravant:document-menu')
  const selected = { save: true, shorten: true, exportable: true, removable: false }
  setMenu(host.trusted.event(), selected)
  assert.equal(item('export').enabled, false)
  setMenu(host.work.event(), selected)
  assert.deepEqual(['save', 'shorten', 'export', 'delete'].map(id => item(id).enabled), [true, true, true, false])
  assert.equal(item('export').label, 'Export…')
  setMenu(host.work.event(), { save: false, shorten: false, exportable: false, removable: false })
  assert.equal(item('export').enabled, false)
})

test('About is last in Help and exposes configuration and program paths only to the workbench', async t => {
  const host = await launch(t, { hasWorkspace: false })
  const help = host.menu().find(item => item.id === 'help')
  assert.equal(help.submenu.at(-1).label, 'About NARRAVANT…')
  for (const link of help.submenu.slice(0, 3)) link.click()
  assert.deepEqual(host.openedLinks, [
    'https://github.com/irioka/narravant', 'https://github.com/irioka/narravant/releases', 'https://github.com/sponsors/irioka',
  ])
  const getAboutInfo = host.handlers.get('narravant:about-info')
  assert.equal(await getAboutInfo(host.trusted.event()), null)
  const info = await getAboutInfo(host.work.event())
  assert.equal(info.configurationFile, host.configPath)
  assert.ok(info.applicationFolder)
  assert.equal(existsSync(host.configPath), false)
})

test('first launch opens the library directly without backup or restore IPC', async t => {
  const host = await launch(t, { hasWorkspace: false })
  assert.ok(host.work)
  assert.equal(host.work.options.title, 'NARRAVANT v0.10.0')
  assert.deepEqual(
    [host.work.options.x, host.work.options.y, host.work.options.width, host.work.options.height],
    [160, 40, 1600, 960],
  )
  assert.equal(host.startupWindows, 1)
  assert.deepEqual(host.operations, ['start:null'])
  assert.equal(host.state(), initial)
  assert.equal(host.handlers.has('narravant:workspace-maintenance'), false)
})

test('each new workbench fits and centers in the current display work area', async t => {
  const { work } = await launch(t, { workArea: { x: 32, y: 45, width: 1100, height: 740 } })
  assert.deepEqual([work.options.x, work.options.y, work.options.width, work.options.height], [32, 45, 1100, 740])
})

test('the workbench fits a Full HD display at 125% scaling after the taskbar is excluded', async t => {
  const { work } = await launch(t, { workArea: { x: 0, y: 0, width: 1536, height: 826 }, scaleFactor: 1.25 })
  assert.deepEqual([work.options.x, work.options.y, work.options.width, work.options.height], [2, 2, 1532, 822])
  assert.deepEqual(work.bounds, { x: 2, y: 2, width: 1532, height: 822 })
})

test('notifies the work window only after a key change succeeds, without passing the key', async t => {
  const { handlers, trusted, operations } = await launch(t)
  const set = handlers.get('narravant:credential-set')
  const clear = handlers.get('narravant:credential-clear')
  const start = operations.length
  assert.equal((await set(trusted.event(), ' invalid ')).code, 'CREDENTIAL_INVALID')
  assert.equal((await set(trusted.event(), 'SYNTHETIC-TEST')).status, 'configured')
  assert.equal((await set(trusted.event(), 'SYNTHETIC-REPLACEMENT')).status, 'configured')
  assert.equal((await clear(trusted.event())).status, 'missing')
  assert.deepEqual(operations.slice(start), ['voiceKeySet', 'voiceKeySet', 'voiceKeyCleared'])
})

test('only the exact isolated Settings window can access credential IPC', async t => {
  const { handlers, work, trusted } = await launch(t)
  const status = handlers.get('narravant:credential-status')
  assert.deepEqual(await status(trusted.event()), { status: 'missing' })
  work.webContents.mainFrame.url = trusted.webContents.mainFrame.url
  assert.deepEqual(await status(work.event()), { status: 'unavailable' })
  const set = handlers.get('narravant:credential-set')
  assert.deepEqual(await set(work.event(), 'SYNTHETIC-TEST'), { code: 'CREDENTIAL_UNAVAILABLE' })
  assert.deepEqual(await set(trusted.event(), ' a '), { code: 'CREDENTIAL_INVALID' })
  trusted.webContents.mainFrame.url = origin + '/analysis/new'
  assert.deepEqual(await status(trusted.event()), { status: 'unavailable' })
})

test('opening configuration repairs an empty template and preserves edited YAML', async t => {
  const { handlers, work, trusted, configPath, openedPaths } = await launch(t, { hasWorkspace: false })
  const openConfig = handlers.get('narravant:open-config-directory')
  await writeFile(configPath, '{}\n')
  assert.equal(await openConfig(work.event()), false)
  assert.equal(readFileSync(configPath, 'utf8'), '{}\n')
  assert.equal(await openConfig(trusted.event()), true)
  assert.match(readFileSync(configPath, 'utf8'), /^\{\}\n[\s\S]*^# gemini:\n#   model: bundled-model$/m)
  assert.equal(openedPaths.length, 1)
  const edited = '# user settings\ngemini:\n  model: custom-model\n'
  await writeFile(configPath, edited)
  assert.equal(await openConfig(trusted.event()), true)
  assert.equal(readFileSync(configPath, 'utf8'), edited)
})

test('opening configuration rejects a linked workspace directory', async t => {
  const { directory, handlers, trusted, configPath, openedPaths } = await launch(t, { hasWorkspace: false })
  const outside = join(directory, 'outside')
  await mkdir(outside)
  await rm(dirname(configPath), { recursive: true })
  await symlink(outside, dirname(configPath), process.platform === 'win32' ? 'junction' : 'dir')
  assert.equal(await handlers.get('narravant:open-config-directory')(trusted.event()), false)
  assert.deepEqual(openedPaths, [])
  assert.equal(existsSync(join(outside, 'config.yaml')), false)
})


test('update check requires a menu click and warns before opening GitHub', async t => {
  let dialogOptions
  const request = t.mock.method(global, 'fetch', async () => Response.json({
    tag_name: 'v0.12.0', draft: false, prerelease: false, assets: [],
  }))
  const host = await launch(t, { dialog: {
    async showMessageBox(_window, options) {
      dialogOptions = options
      assert.deepEqual(host.openedLinks, [])
      return { response: 1 }
    },
  } })
  host.trusted.destroy()
  assert.equal(request.mock.callCount(), 0)
  const help = host.menu().find(item => item.id === 'help').submenu
  help.find(item => item.label === 'Online Help (English)').click()
  assert.equal(host.openedLinks.pop(), 'https://irioka.github.io/narravant/en/')
  const item = help.find(item => item.label === 'Check for Updates')
  item.click()
  item.click()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(request.mock.callCount(), 1)
  assert.match(dialogOptions.detail, /GitHub.*itch\.io.*older versions/)
  assert.deepEqual(dialogOptions.buttons, ['Close', 'Release notes'])
  assert.deepEqual(host.openedLinks, ['https://github.com/irioka/narravant/releases/tag/v0.12.0'])
})
