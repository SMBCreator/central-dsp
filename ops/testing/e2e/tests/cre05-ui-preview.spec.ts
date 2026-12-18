import { test, expect, type Page } from '@playwright/test'
import { ADMIN_EMAIL, ADMIN_PASSWORD, Api, FRONTEND, LANDING_HOST, PIXEL_HOST, PUBLIC_HOST, loadStand, makePng, wireNetwork } from './stand'

// CRE-05 (docs/audit/pre_ssp_test_audit.md): просмотр креатива в кабинете не считается показом.
// Вход через форму кабинета (не API), превью открывается кликом по миниатюре. За окно ожидания в открытом
// превью не должно быть ни одного запроса к /api/rtb/*, nurl/burl, пикселям креатива и landing,
// а счётчики кампании (/stats/summary) до и после равны.
//
// Экраны, где открывается превью (frontend/components, места использования):
//  1. /creatives, миниатюра -> CreativePreviewModal            (покрыт: banner, native)
//  2. /moderation, миниатюра -> CreativePreviewModal            (покрыт: banner в очереди «На модерации»)
//  3. /creatives, «Новый креатив» -> CreativeModal, живое превью (не покрыт)
//  4. /campaigns/new, шаг «Креативы» -> CreativeBuilder         (не покрыт здесь; см. cre06-html5-sandbox.spec.ts)
//  5. /campaigns/new, пакетная загрузка -> CreativeBatchPanel   (не покрыт)
// Типы video и push в превью-окне не проверяются: для video нужна загрузка видеофайла, для push нет сценария стенда.

const stand = loadStand()
const WINDOW_MS = 4_000
const WATCHED_HOSTS = [PIXEL_HOST, LANDING_HOST, PUBLIC_HOST]
const COUNTERS = ['bids', 'wins', 'impressions', 'clicks', 'viewable_imps', 'billable_imps', 'spend'] as const

let api: Api
let counterpartyId: string
let kktuCode: string
const created: string[] = []

test.beforeAll(async () => {
  api = await new Api().login()
  const list = await api.call('GET', `/creatives?campaign_id=${stand.campaign_id}`)
  const seed = list.find((c: { id: string }) => c.id === stand.creative_id)
  counterpartyId = seed.counterparty_id
  kktuCode = seed.kktu_code
})

test.afterAll(async () => {
  for (const id of created.splice(0)) await api.call('PATCH', `/creatives/${id}`, { status: 'archived' }, [200, 404])
})

async function counters() {
  const s = await api.call('GET', `/stats/summary?hours=24&campaign_id=${stand.campaign_id}`)
  return Object.fromEntries(COUNTERS.map((k) => [k, s[k]])) as Record<(typeof COUNTERS)[number], number>
}

// Счётчики пишутся асинхронно (предыдущие тесты стенда): ждём, пока два чтения подряд с паузой совпадут.
async function stableCounters() {
  let prev = await counters()
  for (let i = 0; i < 8; i++) {
    await new Promise((r) => setTimeout(r, 5_000))
    const cur = await counters()
    if (JSON.stringify(cur) === JSON.stringify(prev)) return cur
    prev = cur
  }
  throw new Error(`счётчики кампании не стабилизировались за 40 с: ${JSON.stringify(prev)}`)
}

async function seedCreative(kind: 'banner' | 'native', name: string, status?: 'pending') {
  const file = await api.upload(makePng(300, 250, kind === 'banner' ? 11 : 12))
  const base = {
    campaign_id: stand.campaign_id,
    line_item_id: stand.line_item_id,
    name,
    asset_url: file.url,
    click_url: `https://${LANDING_HOST}/landing?utm_source=cdsp`,
    imp_tracker_url: `https://${PIXEL_HOST}/imp-${name.replace(/\W+/g, '')}.gif`,
    click_tracker_url: `https://${PIXEL_HOST}/clk-${name.replace(/\W+/g, '')}`,
    counterparty_id: counterpartyId,
    kktu_code: kktuCode,
  }
  const body =
    kind === 'banner'
      ? { ...base, type: 'banner', subtype: 'static', width: 300, height: 250 }
      : { ...base, type: 'native', native_title: `Заголовок ${name}`, native_description: 'Описание нативного блока', native_cta: 'Перейти' }
  const cr = await api.call('POST', '/creatives', body)
  created.push(cr.id)
  if (status) await api.call('PATCH', `/creatives/${cr.id}`, { status })
  return { cr, marker: file.path.split('/').pop() as string }
}

async function loginViaForm(page: Page) {
  await page.goto(`${FRONTEND}/login`)
  await page.locator('input[type="email"]').fill(ADMIN_EMAIL)
  await page.locator('input[type="password"]').fill(ADMIN_PASSWORD)
  await page.getByRole('button', { name: 'Войти' }).click()
  await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 20_000 })
  const me = await page.evaluate(() => fetch('/api/auth/me', { credentials: 'include' }).then((r) => r.status))
  expect(me, 'сессия кабинета после входа через форму').toBe(200)
}

test('CRE-05: просмотр креатива в кабинете не порождает показов и запросов к RTB/пикселям', async ({ browser }, testInfo) => {
  const names = { banner: `e2e ${stand.run_id} cre05 banner`, native: `e2e ${stand.run_id} cre05 native`, pending: `e2e ${stand.run_id} cre05 pending` }
  const banner = await seedCreative('banner', names.banner)
  await seedCreative('native', names.native)
  const pending = await seedCreative('banner', names.pending, 'pending')

  const context = await browser.newContext({ viewport: { width: 1360, height: 900 } })
  await wireNetwork(context, '')
  const seen: { url: string; at: number }[] = []
  context.on('request', (r) => seen.push({ url: r.url(), at: Date.now() }))
  const page = await context.newPage()

  const before = await stableCounters()
  await loginViaForm(page)

  // Положительный контроль детектора: запрос к приёмнику пикселей из этой же страницы попадает в журнал.
  const controlAt = Date.now()
  await page.evaluate((h) => fetch(`https://${h}/control.gif`, { mode: 'no-cors' }).catch(() => undefined), PIXEL_HOST)
  expect(seen.some((s) => s.at >= controlAt && new URL(s.url).hostname === PIXEL_HOST), 'контроль: запрос к пиксельному хосту виден детектору').toBe(true)

  const opened: string[] = []
  const windows: { screen: string; from: number; to: number }[] = []
  const watch = async (screen: string, body: () => Promise<void>) => {
    const from = Date.now()
    await body()
    await page.waitForTimeout(WINDOW_MS)
    windows.push({ screen, from, to: Date.now() })
    opened.push(screen)
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toHaveCount(0)
  }
  const openThumb = async (name: string) => {
    await page.getByRole('button', { name: `Открыть креатив «${name}» в полном размере` }).click()
    await expect(page.getByRole('dialog')).toBeVisible()
  }

  try {
    await page.goto(`${FRONTEND}/creatives`)
    await watch('creatives/banner', async () => {
      await openThumb(names.banner)
      await expect(page.getByRole('dialog').locator(`img[src*="${banner.marker}"]`)).toBeVisible()
    })
    await watch('creatives/native', async () => {
      await openThumb(names.native)
      await expect(page.getByRole('dialog').getByText(`Заголовок ${names.native}`)).toBeVisible()
    })
    await page.goto(`${FRONTEND}/moderation`)
    await watch('moderation/banner', async () => {
      await openThumb(names.pending)
      await expect(page.getByRole('dialog').locator(`img[src*="${pending.marker}"]`)).toBeVisible()
    })
  } catch (e) {
    await page.screenshot({ path: testInfo.outputPath('cre05-failure.png'), fullPage: true })
    throw e
  }

  // Журнал запросов за всё время с первого открытия превью.
  const start = windows[0].from
  const inWindow = seen.filter((s) => s.at >= start)
  console.log(`CRE-05: окон ${windows.length}, запросов за время просмотра ${inWindow.length}`)
  const forbidden = inWindow.filter((s) => {
    const u = new URL(s.url)
    return /\/rtb\//.test(u.pathname) || /\/(nurl|burl|imp|click|win)\b/.test(u.pathname) || WATCHED_HOSTS.includes(u.hostname)
  })
  const apiPaths = [...new Set(inWindow.filter((s) => new URL(s.url).pathname.startsWith('/api/')).map((s) => new URL(s.url).pathname))]
  console.log(`CRE-05: открыто ${opened.join(', ')}; /api/* за окно: ${apiPaths.join(' ')}`)
  console.log(`CRE-05: счётчики до ${JSON.stringify(before)}`)
  testInfo.annotations.push({ type: 'CRE-05 открыто превью', description: opened.join(', ') })
  testInfo.annotations.push({ type: 'CRE-05 /api/* за окно', description: apiPaths.join(' ') })
  expect(forbidden.map((s) => s.url), 'запросы к /api/rtb/*, nurl/burl, пикселям и landing за время просмотра').toEqual([])
  expect(opened).toEqual(['creatives/banner', 'creatives/native', 'moderation/banner'])

  await page.waitForTimeout(10_000)
  const after = await counters()
  expect(after, 'счётчики кампании до и после просмотра').toEqual(before)
  await context.close()
})
