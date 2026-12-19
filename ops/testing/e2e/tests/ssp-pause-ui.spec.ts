import { test, expect } from '@playwright/test'
import { ADMIN_EMAIL, ADMIN_PASSWORD, Api, BIDDERS, FRONTEND, LANDING_HOST, makePng, bidStatus, loadStand, reloadFeeds, type PartnerCreds } from './stand'

// Пауза SSP-партнёра через интерфейс кабинета (кнопка «Пауза» на /supply, не API) доходит до bidder.
// Привязка к плану (docs/audit/pre_ssp_test_audit.md): в плане нет ID «SSP-pause». Партнёр «не в статусе торгов ->
// ставок нет» - это SSP-05 (срока в критерии нет). Срок «не позже обновления feed, по контракту ≤ ~30 с» записан
// только для паузы КАМПАНИИ (TGT-12). Здесь тот же срок применён к паузе партнёра с запасом 35 с, как задал
// владелец; это допущение теста, а не текст критерия. Статус не ставится: тест доказывает только UI-путь.
// Для паузы создаётся отдельный партнёр, чтобы не ломать A..E других проверок стенда.
// Принудительного reload feed нет: после клика bidder обновляется сам (reload вызывается только до клика).

const stand = loadStand()
const DEADLINE_S = 35
const POLL_MS = 1_000

let api: Api
let partnerId = ''
let creativeId = ''
let creds: PartnerCreds

test.beforeAll(async () => {
  api = await new Api().login()
  // Креатив стенда к этому моменту уже в архиве (прежние проверки), поэтому для торгов создаётся свой.
  const seedList = await api.call('GET', `/creatives?campaign_id=${stand.campaign_id}`)
  const seed = seedList.find((c: { id: string }) => c.id === stand.creative_id)
  const file = await api.upload(makePng(300, 250, 77))
  const cr = await api.call('POST', '/creatives', {
    campaign_id: stand.campaign_id,
    line_item_id: stand.line_item_id,
    type: 'banner',
    subtype: 'static',
    width: 300,
    height: 250,
    name: `e2e ${stand.run_id} ssp-pause`,
    asset_url: file.url,
    click_url: `https://${LANDING_HOST}/landing?utm_source=cdsp`,
    counterparty_id: seed.counterparty_id,
    kktu_code: seed.kktu_code,
  })
  creativeId = cr.id
  const p = await api.call('POST', '/supply-partners', { name: `e2e ${stand.run_id} ssp-pause`, currency: 'RUB', billing_event: 'burl', qps_limit: 1000 })
  partnerId = p.id
  const tok = await api.call('POST', `/supply-partners/${p.id}/token`)
  creds = { endpoint_key: p.endpoint_key, token: tok.token }
  await api.call('PATCH', `/supply-partners/${p.id}`, { status: 'testing' })
  await api.call('PATCH', `/supply-partners/${p.id}`, { status: 'active' })
})

test.afterAll(async () => {
  if (creativeId) await api.call('PATCH', `/creatives/${creativeId}`, { status: 'archived' }, [200, 404])
  if (partnerId) await api.call('PATCH', `/supply-partners/${partnerId}`, { status: 'archived' }, [200, 404, 422])
})

test('SSP-05 (пауза партнёра через UI) и срок как TGT-12: ставки прекращаются на обеих репликах не позже 35 с', async ({ browser }, testInfo) => {
  test.setTimeout(150_000)

  // Предусловие: до паузы партнёр торгует на обеих репликах bidder.
  await reloadFeeds()
  const warm = Date.now()
  let before: number[] = []
  while (Date.now() - warm < 30_000) {
    before = await Promise.all(BIDDERS.map((_, i) => bidStatus(creds, i, stand.run_id)))
    const ref = await Promise.all(BIDDERS.map((_, i) => bidStatus(stand.partners.A, i, stand.run_id)))
    console.log(`SSP-pause: предусловие, новый партнёр ${before.join('/')}, партнёр A стенда ${ref.join('/')}`)
    if (before.every((s) => s === 200)) break
    await new Promise((r) => setTimeout(r, 1_000))
  }
  if (before.some((x) => x !== 200)) {
    const camp = await api.call('GET', `/campaigns/${stand.campaign_id}`)
    console.log(`SSP-pause: диагностика, кампания стенда status=${camp.status} daily_budget=${camp.daily_budget} total_budget=${camp.total_budget}`)
    console.log(`SSP-pause: диагностика, кампания: ${JSON.stringify(camp).slice(0, 1800)}`)
    const crs = await api.call('GET', `/creatives?campaign_id=${stand.campaign_id}`)
    console.log(`SSP-pause: диагностика, креативы: ${JSON.stringify(crs.map((c: { id: string; name: string; status: string; moderation_status?: string }) => [c.id.slice(0, 8), c.name, c.status, c.moderation_status]))}`)
    for (const b of BIDDERS) {
      const m = await (await fetch(`${b}/metrics`)).text().catch(() => '')
      console.log(`SSP-pause: диагностика, no-bid метрики ${b}: ${m.split('\n').filter((l) => /no_?bid/i.test(l) && !l.startsWith('#') && !l.endsWith(' 0')).join(' | ').slice(0, 900)}`)
    }
  }
  expect(before, 'до паузы обе реплики отдают ставку партнёру (200)').toEqual(BIDDERS.map(() => 200))

  const context = await browser.newContext({ viewport: { width: 1360, height: 1000 } })
  const page = await context.newPage()
  await page.goto(`${FRONTEND}/login`)
  await page.locator('input[type="email"]').fill(ADMIN_EMAIL)
  await page.locator('input[type="password"]').fill(ADMIN_PASSWORD)
  await page.getByRole('button', { name: 'Войти' }).click()
  await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 20_000 })

  await page.goto(`${FRONTEND}/supply`)
  const name = `e2e ${stand.run_id} ssp-pause`
  const card = page.locator('div.space-y-3 > *').filter({ hasText: name })
  const pauseBtn = card.getByRole('button', { name: 'Пауза', exact: true })
  try {
    await expect(pauseBtn).toBeVisible({ timeout: 20_000 })
  } catch (e) {
    console.log(`SSP-pause: кнопки на странице: ${JSON.stringify((await page.getByRole('button').allInnerTexts()).slice(0, 40))}`)
    await page.screenshot({ path: testInfo.outputPath('ssp-pause-supply.png'), fullPage: true })
    throw e
  }

  const patched = page.waitForResponse((r) => r.url().includes(`/supply-partners/${partnerId}`) && r.request().method() === 'PATCH')
  const clickedAt = Date.now()
  await pauseBtn.click()
  const resp = await patched
  const patchedAt = Date.now()
  expect(resp.status(), 'PATCH паузы из интерфейса').toBe(200)
  expect(JSON.parse(resp.request().postData() || '{}')).toEqual({ status: 'paused' })

  // Опрос обеих реплик без reload: момент, с которого каждая перестала отдавать ставку, и что она не вернулась.
  const stoppedAt: (number | null)[] = BIDDERS.map(() => null)
  const lastBid: (number | null)[] = BIDDERS.map(() => null)
  const trace: string[] = []
  const limit = clickedAt + 60_000
  while (Date.now() < limit) {
    const tick = Date.now()
    const statuses = await Promise.all(BIDDERS.map((_, i) => bidStatus(creds, i, stand.run_id)))
    trace.push(`${((tick - clickedAt) / 1000).toFixed(1)}s:${statuses.join('/')}`)
    statuses.forEach((s, i) => {
      if (s === 200) {
        lastBid[i] = tick
        stoppedAt[i] = null
      } else if (stoppedAt[i] === null) {
        stoppedAt[i] = tick
      }
    })
    const settled = stoppedAt.every((t) => t !== null && tick - t >= 4_000)
    if (settled) break
    await new Promise((r) => setTimeout(r, POLL_MS))
  }
  console.log(`SSP-pause: хронология (с после клика): ${trace.join(' ')}`)
  const fromClick = stoppedAt.map((t) => (t === null ? null : (t - clickedAt) / 1000))
  const fromPatch = stoppedAt.map((t) => (t === null ? null : (t - patchedAt) / 1000))
  console.log(`SSP-pause: ставки прекратились, с от клика ${JSON.stringify(fromClick)}, с от ответа PATCH ${JSON.stringify(fromPatch)}, последние ставки (мс от клика) ${JSON.stringify(lastBid.map((t) => (t === null ? null : t - clickedAt)))}`)

  stoppedAt.forEach((t, i) => expect(t, `реплика ${i + 1}: ставки прекратились и не вернулись`).not.toBeNull())
  const worst = Math.max(...(fromClick as number[]))
  expect(worst, `ставки прекращены на всех репликах не позже ${DEADLINE_S} с после клика`).toBeLessThanOrEqual(DEADLINE_S)

  await expect(card.getByText(/Пауза|На паузе|paused/i).first()).toBeVisible({ timeout: 10_000 })
  const list = await api.call('GET', '/supply-partners')
  const mine = (Array.isArray(list) ? list : list.items).find((x: { id: string }) => x.id === partnerId)
  expect(mine?.status, 'статус партнёра в API после паузы из UI').toBe('paused')
  await context.close()
})
