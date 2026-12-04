const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { CredentialStore } = require('../dist/credential-store.js')

const mockCrypto = {
  available: async () => true,
  encrypt: async value => Buffer.from(value).map(byte => byte ^ 0xa5),
  decrypt: async data => Buffer.from(data).map(byte => byte ^ 0xa5).toString(),
}

function fakeSidecar({ lose = [], committed = null } = {}) {
  let revision = 0
  let state = 'unknown'
  let pending
  const events = []
  return {
    events,
    value: () => committed,
    async send(frame) {
      events.push({ type: frame.type, revision: frame.revision })
      if (frame.type === 'credential_prepare' && frame.revision > revision) {
        revision = frame.revision
        pending = frame.key
        state = 'prepared'
      }
      if (frame.revision === revision && state === 'prepared') {
        if (frame.type === 'credential_apply') { committed = pending; state = 'applied' }
        if (frame.type === 'credential_abort') state = 'aborted'
      }
      const lost = lose.indexOf(frame.type)
      if (lost >= 0) { lose.splice(lost, 1); throw new Error('Fake lost acknowledgement') }
      return frame.revision === revision ? state : 'unknown'
    },
  }
}

async function fixture(t, crypto = mockCrypto, disk = fs) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'narravant-credential-test-'))
  t.after(() => fs.rm(root, { recursive: true, force: true }))
  const file = path.join(root, 'secrets', 'gemini.enc')
  return { file, store: new CredentialStore(file, crypto, disk) }
}

test('parallel updates and lost prepare/apply ACKs converge using the same revisions', async t => {
  const { file, store } = await fixture(t)
  const sidecar = fakeSidecar({ lose: ['credential_prepare', 'credential_apply'] })
  assert.deepEqual(await store.load(), { status: 'missing' })
  assert.deepEqual(store.current, { status: 'missing' })
  await Promise.all([
    store.change('synthetic-first', sidecar),
    store.change('synthetic-second', sidecar),
  ])
  assert.equal(sidecar.value(), 'synthetic-second')
  assert.deepEqual(sidecar.events.map(event => event.revision), [1, 1, 1, 1, 2, 2])
  const ciphertext = await fs.readFile(file)
  assert.equal(ciphertext.includes('synthetic'), false)
  assert.deepEqual(store.current, { status: 'configured', length: 'synthetic-second'.length })
  assert.deepEqual(await store.load(), { status: 'configured', key: 'synthetic-second' })
  assert.deepEqual(store.current, { status: 'configured', length: 'synthetic-second'.length })
  assert.deepEqual(await store.change(null, sidecar), { status: 'missing' })
  assert.deepEqual(store.current, { status: 'missing' })
  assert.equal(sidecar.value(), null)
  await assert.rejects(fs.stat(file), { code: 'ENOENT' })
})

test('failed ciphertext replacement aborts the pending key and retains the old credential', async t => {
  let fail = false
  const { file, store } = await fixture(t, mockCrypto, {
    ...fs, rename: async (...args) => fail ? Promise.reject(new Error('Synthetic write failure')) : fs.rename(...args),
  })
  const sidecar = fakeSidecar()
  await store.change('synthetic-old', sidecar)
  const before = await fs.readFile(file)
  fail = true
  await assert.rejects(store.change('longer-synthetic-new', sidecar), { message: 'CREDENTIAL_SAVE_FAILED' })
  assert.equal(sidecar.value(), 'synthetic-old')
  assert.deepEqual(store.current, { status: 'configured', length: 'synthetic-old'.length })
  assert.equal(sidecar.events.at(-1).type, 'credential_abort')
  assert.deepEqual(await fs.readFile(file), before)
  assert.deepEqual(await fs.readdir(path.dirname(file)), ['gemini.enc'])
})

test('an unconfirmed apply keeps committed ciphertext and settles that revision before another change', async t => {
  const { file, store } = await fixture(t)
  const sidecar = fakeSidecar({
    lose: ['credential_apply', 'credential_status', 'credential_apply', 'credential_status'],
  })
  await assert.rejects(store.change('synthetic-committed', sidecar), { message: 'CREDENTIAL_RECOVERY_REQUIRED' })
  assert.equal(sidecar.value(), 'synthetic-committed')
  assert.equal(await mockCrypto.decrypt(await fs.readFile(file)), 'synthetic-committed')
  assert.deepEqual(await store.change(null, sidecar), { status: 'missing' })
  const secondRevision = sidecar.events.findIndex(event => event.revision === 2)
  assert.ok(secondRevision > 0)
  assert.deepEqual(sidecar.events[secondRevision - 1], { type: 'credential_apply', revision: 1 })
  assert.equal(sidecar.value(), null)
})

test('unavailable protection and encryption/decryption failures expose only fixed statuses', async t => {
  const unavailable = await fixture(t, { ...mockCrypto, available: async () => false })
  await fs.mkdir(path.dirname(unavailable.file))
  await fs.writeFile(unavailable.file, 'synthetic encrypted bytes')
  assert.deepEqual(await unavailable.store.load(), { status: 'unavailable' })
  const sidecar = fakeSidecar()
  await assert.rejects(unavailable.store.change('synthetic', sidecar), { message: 'CREDENTIAL_UNAVAILABLE' })
  const failEncrypt = await fixture(t, { ...mockCrypto, encrypt: async () => { throw new Error('private') } })
  await assert.rejects(failEncrypt.store.change('synthetic', sidecar), { message: 'CREDENTIAL_SAVE_FAILED' })
  assert.equal(sidecar.events.length, 0)
  const failDecrypt = await fixture(t, { ...mockCrypto, decrypt: async () => { throw new Error('private') } })
  await fs.mkdir(path.dirname(failDecrypt.file))
  await fs.writeFile(failDecrypt.file, 'synthetic encrypted bytes')
  assert.deepEqual(await failDecrypt.store.load(), { status: 'unreadable' })
})
