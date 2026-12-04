const assert = require('node:assert/strict')
const { mkdtemp, readFile, rm } = require('node:fs/promises')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
const test = require('node:test')
const { runMaintenance } = require('../dist/backend-process.js')

const stateId = '1'.repeat(32)
const previous = '2'.repeat(32)
const simulate = String.raw`
  const fs = require('node:fs');
  const path = require('node:path');
  const mode = process.argv[1];
  process.stdin.on('data', chunk => {
    const request = JSON.parse(chunk);
    if (request.type !== 'maintenance' || request.protocolVersion !== 1 || request.geminiKey ||
        request.token || request.assetsDir || process.env.GEMINI_API_KEY) process.exit(2);
    const response = { type: 'maintenance_result', operation: request.operation, ok: true };
    if (mode === 'domain') {
      process.exitCode = 1;
      console.log(JSON.stringify({ ...response, ok: false, code: 'LIBRARY_UNSUPPORTED' }));
      return;
    }
    if (mode === 'prepare') {
      Object.assign(response, { stateId: '1'.repeat(32), expectedCurrent: null,
        documents: 2, versions: 3, voices: 4, databaseVersion: 1, stateBytes: 8192, previousBytes: null });
    } else {
      response.stateId = mode === 'stale' ? '2'.repeat(32) : request.stateId;
      response.previousBytes = 4096;
    }
    console.log(JSON.stringify(response));
    if (mode === 'overflow') console.log('a'.repeat(70_000));
    if (mode === 'duplicate') console.log(JSON.stringify(response));
    if (mode === 'delay') setTimeout(() => fs.writeFileSync(path.join(request.workspaceRoot, 'exited'), 'done'), 75);
  });
`

function options(mode, directory = tmpdir()) {
  return {
    command: process.execPath, args: ['-e', simulate, mode], appVersion: '0.10.0',
    workspaceRoot: directory, configDir: directory, assetsDir: directory, geminiKey: 'not-for-maintenance',
  }
}

test('maintenance sends only workspace fields and returns verified preview counts', async () => {
  assert.deepEqual(await runMaintenance(options('prepare'), { operation: 'prepare', source: 'previous' }), {
    ok: true, stateId, expectedCurrent: null, documents: 2, versions: 3, voices: 4, databaseVersion: 1, stateBytes: 8192,
  })
})

test('maintenance waits for the process to exit after the acknowledgement', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'narravant-maintenance-'))
  t.after(() => rm(directory, { recursive: true, force: true }))
  assert.deepEqual(await runMaintenance(options('delay', directory), { operation: 'activate', stateId, expectedCurrent: previous }),
    { ok: true, previousBytes: 4096 })
  assert.equal(await readFile(join(directory, 'exited'), 'utf8'), 'done')
})

for (const mode of ['stale', 'overflow', 'duplicate']) {
  test('activation rejects ' + mode + ' acknowledgement', async () => {
    await assert.rejects(runMaintenance(options(mode), { operation: 'activate', stateId, expectedCurrent: previous }),
      { message: 'PROTOCOL_ERROR' })
  })
}

test('maintenance accepts a sanitized domain failure with a nonzero status', async () => {
  assert.deepEqual(await runMaintenance(options('domain'), { operation: 'prepare', source: 'previous' }),
    { ok: false, code: 'LIBRARY_UNSUPPORTED' })
})
