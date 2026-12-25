import { test, expect } from '@playwright/test'
import { Api, LANDING_HOST, PIXEL_HOST, SSP_HOST, bidWith, loadStand, makePng, wireNetwork } from './stand'

// CRE-04, MAC-06, MAC-11, MAC-12 (docs/audit/pre_ssp_test_audit.md).
// Креатив создаётся через API админа (как в seed_stand.py), ставка берётся у настоящего bidder-go,
// разметка adm исполняется в настоящем Chromium. Браузер на внешние хосты не ходит: PUBLIC_BASE_URL
// стенда перенаправляется на backend, приёмники пикселей и landing — заглушки с журналом запросов.

const stand = loadStand()
let api: Api
let counterpartyId: string
let kktuCode: string
let seq = 0
const created: string[] = []

test.beforeAll(async () => {
  api = await new Api().login()
  const list = await api.call('GET', `/creatives?campaign_id=${stand.campaign_id}`)
  const seed = list.find((c: { id: string }) => c.id === stand.creative_id)
  counterpartyId = seed.counterparty_id
  kktuCode = seed.kktu_code
})

// Креатив теста выводим из торгов сразу: следующий тест ждёт в ставке именно свой креатив.
test.afterEach(async () => {
  for (const id of created.splice(0)) await api.call('PATCH', `/creatives/${id}`, { status: 'archived' }, [200, 404])
})

type Opts = { click_url?: string; imp_tracker_url?: string | null; click_tracker_url?: string | null }

async function newCreative(opts: Opts) {
  seq += 1
  const file = await api.upload(makePng(300, 250, Date.now() % 200 + seq))
  const cr = await api.call('POST', '/creatives', {
    campaign_id: stand.campaign_id,
    line_item_id: stand.line_item_id,
    type: 'banner',
    subtype: 'static',
    width: 300,
    height: 250,
    name: `e2e ${stand.run_id} ${seq}`,
    asset_url: file.url,
    click_url: opts.click_url ?? `https://${LANDING_HOST}/landing?utm_source=cdsp`,
    imp_tracker_url: opts.imp_tracker_url ?? null,
    click_tracker_url: opts.click_tracker_url ?? null,
    counterparty_id: counterpartyId,
    kktu_code: kktuCode,
  })
  created.push(cr.id)
  expect(cr.status).toBe('approved')
  return { cr, file, marker: file.path.split('/').pop() as string }
}

async function render(context: import('@playwright/test').BrowserContext, adm: string) {
  const net = await wireNetwork(context, adm)
  // Подписка до загрузки страницы: adm сам шлёт маячок через 1 с видимости, и тест не должен заканчиваться, пока запрос в полёте (F-21, F-22).
  const viewStatus = context
    .waitForEvent('response', (r) => new URL(r.url()).pathname === '/api/rtb/view')
    .then((r) => r.status(), () => 0)
  const page = await context.newPage()
  await page.goto(`https://${SSP_HOST}/page`)
  return { page, viewStatus, ...net }
}

async function clickThrough(page: import('@playwright/test').Page, marker: string, blocked: string[], adm: string, backendLog: string[]) {
  const link = page.locator(`a:has(img[src*="${marker}"])`)
  const href = await link.getAttribute('href')
  const [popup] = await Promise.all([page.waitForEvent('popup'), link.click()])
  try {
    await popup.waitForURL((u) => u.hostname === LANDING_HOST, { timeout: 15_000 })
  } catch {
    throw new Error(`переход не дошёл до landing: popup=${popup.url()} href=${href} blocked=${JSON.stringify(blocked)} backend=${JSON.stringify(backendLog)} adm=${adm.slice(0, 400)}`)
  }
  expect(backendLog.some((l) => l.startsWith('302 /api/rtb/click -> https://' + LANDING_HOST)), `backend должен ответить 302 на landing: ${backendLog}`).toBe(true)
  return popup
}

test('CRE-04: баннер отображается в браузере, клик ведёт на landing', async ({ context }, testInfo) => {
  const { cr, file, marker } = await newCreative({})
  const { bid } = (await bidWith(stand, marker))!
  const { page, blocked, backendLog, viewStatus } = await render(context, bid.adm)

  const img = page.locator(`img[src*="${marker}"]`)
  await expect(img).toBeVisible()
  const size = await img.evaluate((el: HTMLImageElement) => ({ w: el.naturalWidth, h: el.naturalHeight, ok: el.complete }))
  expect(size, 'картинка реально декодирована браузером').toEqual({ w: 300, h: 250, ok: true })
  expect(file.width).toBe(300)
  await testInfo.attach('banner', { body: await page.screenshot(), contentType: 'image/png' })
  expect(await viewStatus, 'маячок viewability /api/rtb/view должен получить 200').toBe(200)

  const popup = await clickThrough(page, marker, blocked, bid.adm, backendLog)
  const landing = new URL(popup.url())
  expect(landing.pathname).toBe('/landing')
  expect(landing.searchParams.get('utm_source')).toBe('cdsp')
  expect(blocked, 'браузер не должен ходить на внешние хосты').toEqual([])
  expect(cr.id).toBeTruthy()
})

test('MAC-06: пиксели показа и клика вызываются в браузере с подставленными значениями', async ({ context }) => {
  const imp = `https://${PIXEL_HOST}/imp?cr=\${CDSP_CREATIVE_ID}&camp=\${CDSP_CAMPAIGN_ID}&bid=\${CDSP_BID_ID}`
  const clk = `https://${PIXEL_HOST}/clk?cr=\${CDSP_CREATIVE_ID}&camp=\${CDSP_CAMPAIGN_ID}`
  const { cr, marker } = await newCreative({ imp_tracker_url: imp, click_tracker_url: clk })
  const { bid } = (await bidWith(stand, marker))!
  const { page, hits, blocked, backendLog, viewStatus } = await render(context, bid.adm)

  await expect.poll(() => hits.find((h) => h.path === '/imp'), { message: 'пиксель показа не вызван' }).toBeTruthy()
  const impHit = hits.find((h) => h.path === '/imp')!
  expect(impHit.params.get('cr')).toBe(cr.id)
  expect(impHit.params.get('camp')).toBe(stand.campaign_id)
  expect(impHit.params.get('bid')).toBeTruthy()
  expect(impHit.params.toString()).not.toContain('CDSP_')

  expect(hits.find((h) => h.path === '/clk'), 'пиксель клика не должен сработать до клика').toBeUndefined()
  expect(await viewStatus, 'маячок viewability /api/rtb/view должен получить 200').toBe(200)
  await clickThrough(page, marker, blocked, bid.adm, backendLog)
  await expect.poll(() => hits.find((h) => h.path === '/clk'), { message: 'пиксель клика не вызван' }).toBeTruthy()
  const clkHit = hits.find((h) => h.path === '/clk')!
  expect(clkHit.params.get('cr')).toBe(cr.id)
  expect(clkHit.params.get('camp')).toBe(stand.campaign_id)
  expect(clkHit.params.toString()).not.toContain('CDSP_')
})

// Каталог макросов bidder-go (internal/macros/macros.go, Names): все параметры идут в ссылку перехода.
const ALL_MACROS = [
  'BID_ID', 'AUCTION_ID', 'IMP_ID', 'CAMPAIGN_ID', 'GROUP_ID', 'CREATIVE_ID', 'SITE_ID', 'PUBLISHER_ID', 'PLACEMENT_ID',
  'DOMAIN', 'BUNDLE', 'SSP_ID', 'COUNTRY', 'REGION', 'CITY', 'DEVICE_TYPE', 'OS', 'OS_VERSION', 'BROWSER', 'DEVICE_MAKE',
  'DEVICE_MODEL', 'CARRIER', 'CONNECTION', 'LANGUAGE', 'AD_FORMAT', 'SIZE', 'WIDTH', 'HEIGHT', 'TIMESTAMP', 'CACHEBUSTER',
]

test('MAC-12: UTM-разметка попадает в итоговую ссылку перехода, все макросы каталога, спецсимволы закодированы', async ({ context }, testInfo) => {
  const macroQuery = ALL_MACROS.map((m) => `m_${m.toLowerCase()}=\${CDSP_${m}}`).join('&')
  const click = `https://${LANDING_HOST}/promo?utm_source=cdsp&utm_medium=cpm&utm_campaign=\${CDSP_CAMPAIGN_ID}&utm_content=\${CDSP_CREATIVE_ID}&utm_term=a%20b%26c&${macroQuery}`
  const { cr, marker } = await newCreative({ click_url: click })
  const { bid } = (await bidWith(stand, marker))!
  const { page, blocked, backendLog, viewStatus } = await render(context, bid.adm)

  expect(await viewStatus, 'маячок viewability /api/rtb/view должен получить 200').toBe(200)
  const popup = await clickThrough(page, marker, blocked, bid.adm, backendLog)
  const u = new URL(popup.url())
  await testInfo.attach('final-url', { body: u.href, contentType: 'text/plain' })
  expect(u.pathname).toBe('/promo')
  expect(u.searchParams.get('utm_source')).toBe('cdsp')
  expect(u.searchParams.get('utm_medium')).toBe('cpm')
  expect(u.searchParams.get('utm_campaign')).toBe(stand.campaign_id)
  expect(u.searchParams.get('utm_content')).toBe(cr.id)
  expect(u.searchParams.get('utm_term')).toBe('a b&c')
  expect(u.href).not.toContain('CDSP_')
  expect(u.href, 'пробел кодируется как %20, не «+»').not.toMatch(/[ +]/)
  // Каждый макрос каталога присутствует как параметр (значение может быть пустым, если в запросе SSP его нет).
  for (const m of ALL_MACROS) expect(u.searchParams.has(`m_${m.toLowerCase()}`), `параметр m_${m.toLowerCase()} отсутствует`).toBe(true)
  expect(u.searchParams.get('m_creative_id')).toBe(cr.id)
  expect(u.searchParams.get('m_campaign_id')).toBe(stand.campaign_id)
  expect(u.searchParams.get('m_bid_id')).toBeTruthy()
  expect(u.searchParams.get('m_width')).toBe('300')
  expect(u.searchParams.get('m_height')).toBe('250')
  expect(u.searchParams.get('m_timestamp')).toMatch(/^\d+$/)
  expect(u.searchParams.get('m_cachebuster')).toBeTruthy()
})

test('MAC-11: после повторного одобрения новый пиксель попадает в разметку реального BidResponse', async () => {
  const oldPx = `https://${PIXEL_HOST}/imp-old?cr=\${CDSP_CREATIVE_ID}`
  const newPx = `https://${PIXEL_HOST}/imp-new?cr=\${CDSP_CREATIVE_ID}`
  const { cr, marker } = await newCreative({ imp_tracker_url: oldPx })
  const first = (await bidWith(stand, marker))!.bid.adm
  expect(first).toContain('/imp-old')

  // Админ правит пиксель и возвращает креатив на модерацию, затем одобряет повторно (без ручного ОРД).
  const patched = await api.call('PATCH', `/creatives/${cr.id}`, { imp_tracker_url: newPx, status: 'pending' })
  expect(patched.status).toBe('pending')
  await api.call('POST', `/moderation/${cr.id}/approve`)

  const second = (await bidWith(stand, 'imp-new')).bid.adm
  expect(second).toContain(`/imp-new?cr=${cr.id}`)
  expect(second).not.toContain('/imp-old')
})
