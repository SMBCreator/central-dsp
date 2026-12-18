import { createHash } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import { test, expect } from '@playwright/test'
import { Api, BACKEND, makePng } from './stand'

// CRE-03: файл креатива доступен после перезапуска backend. Две фазы запускает workflow stand.yml:
// prepare -> `docker compose restart backend` -> verify. Без E2E_PHASE оба теста пропускаются.
const STATE = '/tmp/stand-private/cre03.json'
const sha = (b: Buffer) => createHash('sha256').update(b).digest('hex')

test('CRE-03 prepare: загрузка файла и чтение до перезапуска', async () => {
  test.skip(process.env.E2E_PHASE !== 'prepare')
  const png = makePng(300, 250, 99)
  const api = await new Api().login()
  const up = await api.upload(png)
  const r = await fetch(BACKEND + up.path)
  expect(r.status).toBe(200)
  expect(sha(Buffer.from(await r.arrayBuffer()))).toBe(sha(png))
  writeFileSync(STATE, JSON.stringify({ path: up.path, sha: sha(png) }), { mode: 0o600 })
})

test('CRE-03 verify: тот же файл доступен после перезапуска backend', async () => {
  test.skip(process.env.E2E_PHASE !== 'verify')
  const st = JSON.parse(readFileSync(STATE, 'utf8'))
  const r = await fetch(BACKEND + st.path)
  expect(r.status).toBe(200)
  expect(r.headers.get('content-type')).toContain('image/png')
  expect(sha(Buffer.from(await r.arrayBuffer()))).toBe(st.sha)
})
