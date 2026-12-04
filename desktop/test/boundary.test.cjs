const assert = require('node:assert/strict')
const test = require('node:test')
const { permitsRequest, permitsIpc } = require('../dist/boundary.js')

const origin = 'http://127.0.0.1:18765'
const backend = { origin, owner: 17 }

test('the renderer can reach its backend over HTTP and WebSocket only', () => {
  for (const url of [origin + '/api/v1/tasks/x/progress', 'ws://127.0.0.1:18765/api/v1/playback']) {
    assert.equal(permitsRequest(backend, { url, webContentsId: 17 }), true)
  }
  for (const details of [
    { url: 'http://127.0.0.1:18766/redirect', webContentsId: 17 },
    { url: 'https://127.0.0.1:18765/', webContentsId: 17 },
    { url: 'http://localhost:18765/', webContentsId: 17 },
    { url: 'ws://127.0.0.1:18766/', webContentsId: 17 },
    { url: origin + '/', webContentsId: 18 },
    { url: origin + '/', webContentsId: 17, resourceType: 'subFrame' },
    { url: origin + '/', webContentsId: 17, initiatorOrigin: 'http://127.0.0.1:9' },
  ]) {
    assert.equal(permitsRequest(backend, details), false)
  }
})

test('IPC is restricted to the approved top frame and UI', () => {
  assert.equal(permitsIpc(17, origin + '/analysis/new', backend), true)
  assert.equal(permitsIpc(17, origin + '/api/v1/version', backend), false)
  assert.equal(permitsIpc(18, origin + '/analysis/new', backend), false)
  assert.equal(permitsIpc(17, origin + '/analysis/new', { owner: 17, setupUrl: 'file:///setup/index.html' }), false)
  assert.equal(permitsIpc(17, 'file:///setup/index.html', { owner: 17, setupUrl: 'file:///setup/index.html' }), true)
})
