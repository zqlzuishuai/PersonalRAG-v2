import test from 'node:test'
import assert from 'node:assert/strict'
import { createSessionCheck, loadFolderPath, warmRootFolders, documentsCache, foldersCache, clearLibrary } from '../src/data/workspaceRequests.js'
import { clearAccountProfile, loadAccountProfile, setAccountProfile, accountProfile } from '../src/data/accountProfile.js'

test('session: coalesce, fixed TTL, invalidate in-flight result and never cache 401', async () => {
  let now = 0, calls = 0, user = 'a'
  const session = createSessionCheck(async () => { calls++; return user }, () => now)
  assert.deepEqual(await Promise.all([session.read(), session.read()]), ['a', 'a'])
  now = 29000
  assert.equal(await session.read(), 'a')
  assert.equal(calls, 1)
  now = 30001
  user = 'b'
  assert.equal(await session.read(), 'b')
  session.clear()
  const stale = session.read()
  session.clear()
  assert.equal(await stale, null)
  user = null
  assert.equal(await session.read(), null)
  user = 'c'
  assert.equal(await session.read(), 'c')
  assert.equal(calls, 5)
})

test('start all ancestor, child and document reads before any response; validate path', async () => {
  const calls = []
  let release
  const gate = new Promise(resolve => { release = resolve })
  const folder = async id => {
    calls.push(id)
    await gate
    return [{ id: id === null ? 'a' : id === 'a' ? 'b' : 'c' }]
  }
  const docs = async () => { calls.push('docs'); await gate; return { documents: [] } }
  const pending = loadFolderPath(['a', 'b'], folder, docs)
  await Promise.resolve()
  assert.deepEqual(calls, [null, 'a', 'b', 'docs'])
  release()
  const { trail, children } = await pending
  assert.deepEqual(trail.map(x => x.id), ['a', 'b'])
  assert.equal(children[0].id, 'c')
  await assert.rejects(loadFolderPath(['other'], folder, docs), /找不到/)
})

test('returning to library reuses reads, writes and session reset invalidate them', async () => {
  let n = 0
  const read = () => ++n
  assert.equal(await documentsCache.load('url', read), 1)
  assert.equal(await foldersCache.load(null, read), 2)
  assert.equal(await documentsCache.load('url', read), 1)
  documentsCache.clear()
  assert.equal(await documentsCache.load('url', read), 3)
  assert.equal(await foldersCache.load(null, read), 2)
  clearLibrary()
  assert.equal(await foldersCache.load(null, read), 4)
  assert.equal(await documentsCache.load('url', read), 5)
})

test('late account refresh cannot overwrite an edit', async t => {
  clearAccountProfile()
  t.after(clearAccountProfile)
  let finish
  t.mock.method(globalThis, 'fetch', () => new Promise(resolve => { finish = resolve }))
  const pending = loadAccountProfile({ force: true })
  setAccountProfile({ display_name: 'edited' })
  finish({ ok: true, status: 200, json: async () => ({ display_name: 'old' }) })
  await pending
  assert.equal(accountProfile.value.display_name, 'edited')
})

test('sidebar and repeated account visits reuse fresh data; expiry reloads', async t => {
  clearAccountProfile()
  t.after(clearAccountProfile)
  let now = 10
  t.mock.method(Date, 'now', () => now)
  const api = t.mock.method(globalThis, 'fetch', async () => Response.json({ display_name: 'name' }))
  await loadAccountProfile()
  now += 29999
  await loadAccountProfile()
  assert.equal(api.mock.callCount(), 1)
  now += 2
  await loadAccountProfile()
  assert.equal(api.mock.callCount(), 2)
})

test('only warm two root entries, never on data saver or deep links', async () => {
  const calls = []
  const roots = ['a', 'b', 'c', 'd'].map(id => ({ id }))
  const read = async id => { calls.push(id); throw new Error('offline') }
  warmRootFolders(roots, ['a'], read, false)
  warmRootFolders(roots, [], read, true)
  assert.deepEqual(calls, [])
  warmRootFolders(roots, [], read, false)
  assert.deepEqual(calls, ['a', 'b'])
})

test('invalid long directory paths stop within one small batch', async () => {
  let count = 0
  await assert.rejects(loadFolderPath(Array.from({ length: 100 }, (_, i) => String(i)),
    async () => { count++; return [] }, async () => ({})), /找不到/)
  assert.ok(count <= 6)
})
