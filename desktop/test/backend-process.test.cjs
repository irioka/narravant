const assert = require('node:assert/strict')
const test = require('node:test')
const { BackendProcess } = require('../dist/backend-process.js')

const simulate = String.raw`
  const readline = require('node:readline');
  const http = require('node:http');
  const mode = process.argv[1];
  const input = readline.createInterface({ input: process.stdin });
  let server;
  input.on('line', line => {
    const frame = JSON.parse(line);
    if (frame.type === 'shutdown') { if (server) server.close(); input.close(); return; }
    if (frame.type === 'settings_status') {
      const text = mode === 'task-diagnostic' ? 'synthetic-model' : 'x'.repeat(70_000);
      console.log(JSON.stringify({ type: 'settings', requestId: frame.requestId, text, voice: 'synthetic-voice', overrides: [] }));
      return;
    }
    if (mode === 'early-exit') process.exit(1);
    if (mode === 'silent') return;
    if (mode === 'bad-bind') { console.log(JSON.stringify({ type: 'failed', code: 'BIND_FAILED' })); return; }
    if (mode === 'wrong-protocol' || mode === 'wrong-version') {
      console.log(JSON.stringify({ type: 'ready', protocolVersion: mode === 'wrong-protocol' ? 99 : 1,
        port: 12345, version: mode === 'wrong-version' ? '9.0.0' : '0.10.0' }));
      return;
    }
    server = http.createServer((request, response) => {
      if (mode === 'redirect') { response.writeHead(302, { location: '/redirect-target' }).end(); return; }
      if (request.headers['x-narravant-session'] !== frame.token) { response.writeHead(401).end(); return; }
      response.end(JSON.stringify(request.url === '/healthz'
        ? { status: 'ok', service: 'narravant' } : { version: '0.10.0' }));
    });
    server.listen(0, '127.0.0.1', () => {
      console.log(JSON.stringify({ type: 'ready', protocolVersion: 1, port: server.address().port, version: '0.10.0' }));
      if (mode === 'task-diagnostic') console.log(JSON.stringify({ type: 'task_failure', operation: 'document_import',
        code: 'IMPORT_FAILED', retryable: false, providerStatus: 404 }));
    });
  });
`

function backend(mode, startupTimeoutMs = 3000, onTaskFailure) {
  return new BackendProcess({
    command: process.execPath, args: ['-e', simulate, mode], appVersion: '0.10.0',
    workspaceRoot: '/unused', configDir: '/unused', assetsDir: '/unused', startupTimeoutMs, onTaskFailure,
  })
}

test('delivers task diagnostics independently of progress requests and control replies', async () => {
  const seen = []
  const process = backend('task-diagnostic', 3000, frame => {
    seen.push(frame)
    throw new Error('Synthetic diagnostic error')
  })
  try {
    await process.start(() => assert.fail('unexpected exit'))
    assert.deepEqual(seen, [{ type: 'task_failure', operation: 'document_import', code: 'IMPORT_FAILED',
      retryable: false, providerStatus: 404 }])
    assert.equal((await process.effectiveModels()).text, 'synthetic-model')
  } finally {
    await process.stop()
  }
})

for (const [mode, code] of Object.entries({
  'early-exit': 'SIDECAR_EXITED', 'silent': 'STARTUP_TIMEOUT', 'wrong-protocol': 'PROTOCOL_ERROR',
  'wrong-version': 'VERSION_MISMATCH', 'bad-bind': 'BIND_FAILED', 'redirect': 'HEALTH_CHECK_FAILED',
})) {
  test('startup rejects ' + mode, async () => {
    const process = backend(mode, mode === 'silent' ? 120 : 3000)
    await assert.rejects(process.start(() => {}), { message: code })
    assert.equal(process.available, false)
  })
}

test('a ready child is checked and confirmed stopped before releasing the session', async () => {
  const process = backend('normal')
  const origin = await process.start(() => assert.fail('unexpected exit'))
  assert.match(origin, /^http:\/\/127\.0\.0\.1:/)
  assert.equal(process.available, true)
  await process.stop()
  assert.equal(process.available, false)
  await assert.rejects(fetch(origin + '/healthz'))
})

test('oversized post-ready replies fail the control channel without blocking local HTTP or shutdown', async () => {
  const process = backend('normal')
  const origin = await process.start(() => assert.fail('unexpected exit'))
  try {
    await assert.rejects(process.effectiveModels(), { message: 'CONTROL_UNAVAILABLE' })
    await assert.rejects(process.effectiveModels(), { message: 'SIDECAR_UNAVAILABLE' })
    const response = await fetch(origin + '/healthz', { headers: { 'X-Narravant-Session': process.token } })
    assert.equal(response.status, 200)
  } finally {
    await process.stop()
  }
})
