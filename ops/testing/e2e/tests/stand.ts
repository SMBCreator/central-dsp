import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { deflateSync } from 'node:zlib'
import type { BrowserContext } from '@playwright/test'

export const BACKEND = process.env.E2E_BACKEND || 'http://127.0.0.1:18000'
export const FRONTEND = process.env.E2E_FRONTEND || 'http://127.0.0.1:13000'
export const BIDDERS = (process.env.E2E_BIDDERS || 'http://127.0.0.1:18090,http://127.0.0.1:18091').split(',')
export const PUBLIC_BASE = process.env.E2E_PUBLIC_BASE || 'https://ci-stand.centraldsp.example'
export const PUBLIC_HOST = new URL(PUBLIC_BASE).hostname
export const ADMIN_EMAIL = process.env.E2E_ADMIN_EMAIL || ''
export const ADMIN_PASSWORD = process.env.E2E_ADMIN_PASSWORD || ''
export const INTERNAL_TOKEN = process.env.E2E_INTERNAL_TOKEN || ''

// Хосты «внешнего мира» внутри теста: браузер к ним не ходит, запросы перехватываются.
export const SSP_HOST = 'ssp.e2e-stand.example'
export const LANDING_HOST = 'landing.example.com'
export const PIXEL_HOST = 'px.example.org'

export type Stand = {
  run_id: string
  campaign_id: string
  line_item_id: string
  creative_id: string
  partners: Record<string, { id: string; endpoint_key: string; token: string }>
}

export function loadStand(): Stand {
  return JSON.parse(readFileSync(process.env.E2E_STAND_FILE || '/tmp/stand-private/stand.json', 'utf8'))
}

export class Api {
  cookie = ''
  constructor(private base = BACKEND) {}

  async call(method: string, path: string, body?: unknown, ok: number[] = [200, 201, 204]) {
    const headers: Record<string, string> = { Origin: this.base }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    if (this.cookie) headers.Cookie = this.cookie
    const r = await fetch(this.base + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      redirect: 'manual',
    })
    for (const c of r.headers.getSetCookie()) {
      if (c.startsWith('cdsp_session=')) this.cookie = c.split(';', 1)[0]
    }
    const text = await r.text()
    if (!ok.includes(r.status)) throw new Error(`${method} ${path}: HTTP ${r.status} ${text.slice(0, 300)}`)
    return text ? JSON.parse(text) : null
  }

  /** Ответ как есть (статус и тело текстом): для CSV и проверок отказа без исключения. */
  async raw(method: string, path: string, body?: unknown) {
    const headers: Record<string, string> = { Origin: this.base }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    if (this.cookie) headers.Cookie = this.cookie
    const r = await fetch(this.base + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), redirect: 'manual' })
    return { status: r.status, text: await r.text(), contentType: r.headers.get('content-type') || '' }
  }

  async login(email = ADMIN_EMAIL, password = ADMIN_PASSWORD) {
    await this.call('POST', '/auth/login', { email, password })
    return this
  }

  async upload(png: Buffer, name = 'banner.png') {
    const fd = new FormData()
    fd.append('file', new Blob([new Uint8Array(png)], { type: 'image/png' }), name)
    const r = await fetch(BACKEND + '/creatives/upload', {
      method: 'POST',
      headers: { Origin: BACKEND, Cookie: this.cookie },
      body: fd,
    })
    const text = await r.text()
    if (r.status !== 200) throw new Error(`upload: HTTP ${r.status} ${text.slice(0, 300)}`)
    return JSON.parse(text) as { url: string; path: string; size: number; width: number; height: number }
  }
}

function crc32(buf: Buffer) {
  let c = ~0
  for (const b of buf) {
    c ^= b
    for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1))
  }
  return ~c >>> 0
}

function chunk(type: string, data: Buffer) {
  const len = Buffer.alloc(4)
  len.writeUInt32BE(data.length)
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data])
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(body))
  return Buffer.concat([len, body, crc])
}

/** Валидный PNG w×h с градиентом (каждый тест получает уникальный файл через seed). */
export function makePng(w: number, h: number, seed = 0) {
  const row = Buffer.alloc(1 + w * 3)
  const raw = Buffer.alloc(row.length * h)
  for (let y = 0; y < h; y++) {
    const o = y * row.length
    raw[o] = 0
    for (let x = 0; x < w; x++) {
      raw[o + 1 + x * 3] = (x + seed) & 255
      raw[o + 2 + x * 3] = y & 255
      raw[o + 3 + x * 3] = (seed * 7) & 255
    }
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(w, 0)
  ihdr.writeUInt32BE(h, 4)
  ihdr[8] = 8
  ihdr[9] = 2
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ])
}

export async function reloadFeeds() {
  for (const b of BIDDERS) {
    const r = await fetch(`${b}/internal/feed/reload`, {
      method: 'POST',
      headers: { 'X-CentralDSP-Internal-Check': INTERNAL_TOKEN },
    })
    if (r.status !== 200) throw new Error(`feed reload ${b}: HTTP ${r.status}`)
  }
}

export type PartnerCreds = { endpoint_key: string; token: string }

/** Статус ответа bidder на ставку партнёра (200 - ставка, 204/401/403 - отказ), без исключений. */
export async function bidStatus(p: PartnerCreds, bidderIdx = 0, runId = 'x') {
  const r = await fetch(`${BIDDERS[bidderIdx % BIDDERS.length]}/rtb/bid/${p.endpoint_key}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CentralDSP-Token': p.token },
    body: JSON.stringify(bidRequest(runId)),
  })
  await r.text()
  return r.status
}

export function bidRequest(runId: string) {
  return {
    id: `e2e-${runId}-${Math.random().toString(16).slice(2, 14)}`,
    test: 1,
    imp: [{ id: '1', banner: { w: 300, h: 250, format: [{ w: 300, h: 250 }] }, bidfloor: 0.1, bidfloorcur: 'RUB' }],
    site: { id: 'e2e-site', domain: 'example.ru', page: 'https://example.ru/news' },
    device: { ua: 'Mozilla/5.0 (cdsp-e2e)', ip: '203.0.113.10', os: 'Android', devicetype: 1, ifa: crypto.randomUUID(), geo: { country: 'RUS' } },
    user: { id: crypto.randomUUID() },
    at: 1,
    tmax: 500,
    cur: ['RUB'],
  }
}

/** Реальная ставка через bidder (test=1: бюджет не трогаем). */
export async function bid(stand: Stand, partner = 'A', bidderIdx = 0) {
  const p = stand.partners[partner]
  const req = {
    id: `e2e-${stand.run_id}-${Math.random().toString(16).slice(2, 14)}`,
    test: 1,
    imp: [{ id: '1', banner: { w: 300, h: 250, format: [{ w: 300, h: 250 }] }, bidfloor: 0.1, bidfloorcur: 'RUB' }],
    site: { id: 'e2e-site', domain: 'example.ru', page: 'https://example.ru/news' },
    device: { ua: 'Mozilla/5.0 (cdsp-e2e)', ip: '203.0.113.10', os: 'Android', devicetype: 1, ifa: crypto.randomUUID(), geo: { country: 'RUS' } },
    user: { id: crypto.randomUUID() },
    at: 1,
    tmax: 500,
    cur: ['RUB'],
  }
  const r = await fetch(`${BIDDERS[bidderIdx % BIDDERS.length]}/rtb/bid/${p.endpoint_key}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CentralDSP-Token': p.token },
    body: JSON.stringify(req),
  })
  if (r.status === 204) return null
  if (r.status !== 200) throw new Error(`bid: HTTP ${r.status}`)
  const b = (await r.json()).seatbid[0].bid[0]
  return { bid: b as { id: string; adm: string; nurl: string }, request: req }
}

/** Ждёт ставку, в adm которой есть marker (feed на репликах подхватывает изменения не мгновенно). */
export async function bidWith(stand: Stand, marker: string, attempts = 30) {
  await reloadFeeds()
  let last = ''
  for (let i = 0; i < attempts; i++) {
    const res = await bid(stand, 'A', i)
    last = res ? res.bid.adm : '(204)'
    if (res && res.bid.adm.includes(marker)) return res
    await new Promise((r) => setTimeout(r, 500))
  }
  throw new Error(`ставка с ${marker} не получена за ${attempts} попыток; последний adm: ${last.slice(0, 300)}`)
}

export type Hit = { host: string; path: string; params: URLSearchParams; at: number }

/**
 * Сеть браузера теста: PUBLIC_BASE -> backend на loopback, SSP-страница и внешние хосты — заглушки,
 * всё остальное блокируется (никакого трафика наружу). Возвращает журнал попаданий на хосты-приёмники.
 */
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

// Негативный контроль F-21: медленный прокси перед backend, чтобы запрос маячка оставался в полёте.
function slowBackend(delayMs: number): Promise<string> {
  const server = createServer(async (req, res) => {
    await sleep(delayMs)
    const upstream = await fetch(BACKEND + req.url)
    res.writeHead(upstream.status, { 'content-type': upstream.headers.get('content-type') || 'image/gif' })
    res.end(Buffer.from(await upstream.arrayBuffer()))
  })
  server.unref()
  return new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve(`http://127.0.0.1:${(server.address() as AddressInfo).port}`)))
}

export async function wireNetwork(context: BrowserContext, adm: string) {
  const hits: Hit[] = []
  const blocked: string[] = []
  const backendLog: string[] = []
  await context.route('**/*', async (route) => {
    const url = new URL(route.request().url())
    if (url.hostname === PUBLIC_HOST) {
      let base = BACKEND
      if (url.pathname === '/api/rtb/view') {
        // Только негативный контроль CRE-04 (stand.yml): подменённый статус и медленный ответ маячка.
        const fault = Number(process.env.E2E_VIEW_STATUS || 0)
        if (fault) return route.fulfill({ status: fault })
        const delay = Number(process.env.E2E_VIEW_DELAY_MS || 0)
        if (delay) base = await slowBackend(delay)
      }
      const resp = await context.request.fetch(base + url.pathname + url.search, { maxRedirects: 0, failOnStatusCode: false })
      const location = resp.headers()['location']
      backendLog.push(`${resp.status()} ${url.pathname} -> ${location ?? '-'}`)
      if (resp.status() >= 300 && resp.status() < 400 && location) {
        // Playwright не прогоняет цель 3xx-редиректа через route(): отдаём 200 с переходом на тот же Location,
        // а реальный статус и Location ответа backend сохраняем в backendLog для проверки в тесте.
        const target = JSON.stringify(location)
        return route.fulfill({ status: 200, contentType: 'text/html', body: `<!doctype html><script>location.replace(${target})</script>` })
      }
      return route.fulfill({ response: resp })
    }
    if (url.hostname === SSP_HOST) {
      return route.fulfill({ status: 200, contentType: 'text/html', body: `<!doctype html><html><body><h1>ssp page</h1>${adm}</body></html>` })
    }
    if (url.hostname === PIXEL_HOST || url.hostname === LANDING_HOST) {
      hits.push({ host: url.hostname, path: url.pathname, params: url.searchParams, at: Date.now() })
      if (url.hostname === PIXEL_HOST) {
        const gif = Buffer.from('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7', 'base64')
        return route.fulfill({ status: 200, contentType: 'image/gif', body: gif })
      }
      // Держит тест дольше секунды, чтобы маячок viewability гарантированно успел уйти (F-21).
      await sleep(Number(process.env.E2E_LANDING_DELAY_MS || 0))
      return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><title>landing</title><p>landing</p>' })
    }
    if (['127.0.0.1', 'localhost'].includes(url.hostname)) return route.continue()
    blocked.push(url.href)
    return route.abort()
  })
  return { hits, blocked, backendLog }
}
