// 工作流和广播服务共同校验。开发版编号按数值排序，避免 dev.10 排在 dev.9 之前。
const part = '(?:0|[1-9][0-9]{0,8})'
export const stablePattern = new RegExp('^' + part + '(?:\\.' + part + '){2}$')
const devPattern = new RegExp('^' + stablePattern.source.slice(1, -1) + '-dev\\.[1-9][0-9]{0,8}$')

export function devKey(version) {
  if (typeof version !== 'string' || !devPattern.test(version)) return null
  return version.split(/\.|-dev\./).map(n => n.padStart(9, '0')).join('')
}

export function validDev({ version, date, commit, notes }) {
  return Boolean(devKey(version))
    && typeof date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(date)
    && Number.isFinite(Date.parse(date)) && new Date(date).toISOString().startsWith(date)
    && typeof commit === 'string' && /^[a-f0-9]{40}$/.test(commit)
    && typeof notes === 'string' && notes.length <= 3000 && /^- \S/m.test(notes)
    && !/^#{1,2}\s|\[CQ:|\0/im.test(notes)
}

// 首次订阅只读最新一条。此后按游标逐条读取，停机期间的手动公告不会互相覆盖。
export async function readDev(db, after) {
  const fields = 'SELECT version, date, sha AS "commit", notes, published_at AS publishedAt FROM dev_releases'
  const row = after
    ? await db.prepare(fields + ' WHERE sort_key > ? ORDER BY sort_key LIMIT 1').bind(devKey(after)).first()
    : await db.prepare(fields + ' ORDER BY sort_key DESC LIMIT 1').first()
  return { channel: 'dev', branch: 'dev', version: '', ...row }
}

export async function publishDev(db, body) {
  const { version, date, commit, notes } = body
  const key = devKey(version)
  // 在同一条 SQL 中检查单调性和插入。重跑仅接受完全相同的快照。
  await db.prepare(
    'INSERT INTO dev_releases (sort_key, version, date, sha, notes, published_at) '
    + 'SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM dev_releases WHERE sort_key >= ?)',
  ).bind(key, version, date, commit, notes, Date.now(), key).run()
  const row = await db.prepare('SELECT date, sha, notes FROM dev_releases WHERE sort_key = ?').bind(key).first()
  return row?.date === date && row.sha === commit && row.notes === notes
}
