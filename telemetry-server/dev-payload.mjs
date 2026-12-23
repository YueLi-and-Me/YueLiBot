import { readFileSync } from 'node:fs'
import { validDev } from './src/dev-announcement.mjs'

const [version, commit] = process.argv.slice(2)
const sections = readFileSync('CHANGELOG.dev.md', 'utf8').replaceAll('\r\n', '\n').split(/^## /m).slice(1)
const matches = sections.filter(section => section.startsWith('[' + version + ']'))
if (matches.length !== 1) throw new Error('开发版日志必须有且只有一个匹配的版本')
const [header, ...lines] = matches[0].split('\n')
const date = header.match(/^\[[^\]]+\] - (\d{4}-\d{2}-\d{2})$/)?.[1]
const payload = { channel: 'dev', version, commit, date, notes: lines.join('\n').trim() }
if (!validDev(payload)) throw new Error('请检查开发版号、日期、提交和正文，至少需要一条列表项且正文最多 3000 字符')
process.stdout.write(JSON.stringify(payload))
