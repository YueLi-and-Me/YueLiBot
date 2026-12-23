import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import worker from './src/index.js'

const dev = {
  channel: 'dev', version: '0.3.2-dev.9', notes: '- 开发版更新',
  date: '2026-12-19', commit: 'a'.repeat(40),
}

test('手动工作流只提取指定版本并拒绝缺失、重复、空正文', t => {
  const cwd = mkdtempSync(join(tmpdir(), 'dev-notes-'))
  t.after(() => rmSync(cwd, { recursive: true }))
  const run = text => {
    writeFileSync(join(cwd, 'CHANGELOG.dev.md'), text)
    return spawnSync(process.execPath, [
      fileURLToPath(new URL('./dev-payload.mjs', import.meta.url)), dev.version, dev.commit,
    ], { cwd, encoding: 'utf8' })
  }
  const header = '## [' + dev.version + '] - ' + dev.date + '\r\n'
  const section = header + dev.notes + '\r\n'
  assert.deepEqual(JSON.parse(run(section + '## [其他]\n- 另一版').stdout), dev)
  for (const text of ['', header, section + section]) assert.notEqual(run(text).status, 0)
})

test('使用内存 SQLite 验证广播路由、版本顺序和快照不可变性', async t => {
  const db = new DatabaseSync(':memory:')
  t.after(() => db.close())
  const schema = readFileSync(new URL('./schema.sql', import.meta.url), 'utf8')
  db.exec(schema)
  db.exec(schema)
  const env = {
    UPDATE_TOKEN: 'test',
    DB: { prepare(sql) {
      const stmt = db.prepare(sql)
      const bind = (...args) => ({ first: () => stmt.get(...args), run: () => ({ meta: stmt.run(...args) }) })
      return { bind, ...bind() }
    } },
  }
  const url = 'https://example.test/update/'
  const get = async query => (await worker.fetch(new Request(url + 'latest' + query), env)).json()
  const post = async (body, token = 'test') => (await worker.fetch(new Request(url + 'publish', {
    method: 'POST', headers: { Authorization: 'Bearer ' + token }, body: JSON.stringify(body),
  }), env)).status
  assert.equal((await get('?channel=dev')).version, '')
  assert.equal(await post(dev, 'bad'), 401)
  for (const bad of [{ date: '2026-02-30' }, { notes: '- [CQ:at,qq=all]' }, { commit: 'bad' },
    { channel: 'typo' }, { version: '0.3.2' }, { channel: 'stable' }]) {
    assert.equal(await post({ ...dev, ...bad }), 400)
  }
  assert.equal(await post({ version: '0.3.2' }), 204)
  assert.equal(await post({ version: '0.3.1' }), 409)
  assert.equal(await post({ version: '0.3.2' }), 204)
  assert.equal(await post(dev), 204)
  assert.equal(await post(dev), 204)
  assert.equal(await post({ ...dev, notes: '- 修改' }), 409)
  assert.equal(await post({ ...dev, version: '0.3.2-dev.8' }), 409)
  for (const n of [10, 11]) assert.equal(await post({ ...dev, version: '0.3.2-dev.' + n }), 204)
  assert.equal((await get('')).version, '0.3.2')
  assert.equal(await post({ version: '0.3.10' }), 204)
  assert.equal((await get('')).version, '0.3.10')
  assert.equal((await get('?channel=dev')).version, '0.3.2-dev.11')
  assert.equal((await get('?channel=dev&after=0.3.2-dev.9')).version, '0.3.2-dev.10')
  assert.equal((await get('?channel=dev&after=0.3.2-dev.11')).version, '')
})
