const assert = require('node:assert/strict')
const test = require('node:test')
const { checkForUpdates } = require('../dist/updates')

const stable = {
  tag_name: 'v0.12.10', draft: false, prerelease: false,
  assets: ['win-x64.zip', 'mac-arm64.dmg'].map(suffix => ({
    name: 'NARRAVANT-0.12.10-' + suffix, browser_download_url: 'https://example.org/untrusted',
  })),
}
const reply = body => async (url, options) => {
  assert.equal(url, 'https://api.github.com/repos/irioka/narravant/releases/latest')
  assert.equal(options.redirect, 'error')
  return Response.json(body)
}
test('compares numeric components and only constructs trusted matching links', async () => {
  for (const [os, cpu, suffix] of [['win32', 'x64', 'win-x64.zip'], ['darwin', 'arm64', 'mac-arm64.dmg']]) {
    const result = await checkForUpdates('0.12.9', os, cpu, reply(stable))
    assert.equal(result.status, 'available')
    assert.equal(result.notes, 'https://github.com/irioka/narravant/releases/tag/v0.12.10')
    assert.equal(result.download, 'https://github.com/irioka/narravant/releases/download/v0.12.10/NARRAVANT-0.12.10-' + suffix)
  }
  assert.equal((await checkForUpdates('0.12.0', 'win32', 'arm64', reply(stable))).download, undefined)
  assert.equal((await checkForUpdates('0.12.0', 'win32', 'x64', reply({...stable, assets: []}))).download, undefined)
})
test('distinguishes current, missing, and network errors', async () => {
  const check = fetcher => checkForUpdates('0.12.10', 'win32', 'x64', fetcher)
  for (const tag_name of ['v0.12.10', 'v0.9.9']) {
    assert.equal((await check(reply({ ...stable, tag_name }))).status, 'current')
  }
  for (const patch of [{draft: true}, {prerelease: true}, {tag_name:'v0.13.0-rc1'}, {tag_name:'../untrusted'}]) {
    assert.equal((await check(reply({...stable, ...patch}))).status, 'empty')
  }
  assert.equal((await check(async () => new Response(null, {status:404}))).status, 'empty')
  assert.equal((await check(async () => new Response(null, {status:403}))).status, 'failed')
  assert.equal((await check(async () => { throw new Error('offline') })).status, 'failed')
})
