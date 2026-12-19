import { test, expect } from '@playwright/test'
import { ADMIN_EMAIL, Api, BACKEND, FRONTEND, loadStand } from './stand'

// ACC-07 (docs/audit/pre_ssp_test_audit.md): «CSV-экспорт и публичный отчёт» -> «Только разрешённые данные».
// Роли: менеджер (создаёт ссылки и выгружает), клиент без флагов, гость-viewer, второй менеджер как «чужой клиент».
// Ни одна проверка не выполняется под админом, кроме контроля, что выгрузка у админа существует.
// Что проверяется: (1) публичный отчёт по токену отдаёт только перечисленные поля и только кампании своего
// рекламодателя; (2) журнал действий (audit/log.csv) закрыт для всех, кроме admin; (3) выгрузка скоринга
// не содержит чужих клиентов, партнёров стенда и внутренних идентификаторов, а запрос по чужому campaign_id
// отклоняется; (4) страница публичного отчёта в браузере показывает то же самое.

const stand = loadStand()
const PW = 'Stand-Acc07-Pass-2026!'
const tag = `acc07 ${stand.run_id}`

const SUMMARY_KEYS = ['bids', 'wins', 'impressions', 'clicks', 'spend', 'win_rate', 'ctr', 'ecpm'].sort()
const CAMPAIGN_KEYS = ['id', 'name', 'status', 'impressions', 'clicks', 'spend', 'ctr'].sort()
const SERIES_KEYS = ['ts', 'bids', 'wins', 'impressions', 'clicks', 'spend'].sort()
const TOP_KEYS = ['brand', 'report_name', 'summary', 'series', 'campaigns'].sort()
const BRAND_KEYS = ['name', 'color', 'logo_url'].sort()
const FORBIDDEN_KEY = /(^|_)(user_id|advertiser_id|email|token|markup\w*|supply\w*|ssp\w*|partner\w*|endpoint\w*|bidfloor|floor|cost|net\w*|margin|internal\w*|ip|secret\w*|password\w*)($|_)/i

const api = { admin: new Api(), mgr: new Api(), other: new Api(), client: new Api(), guest: new Api() }
const ids: Record<string, string> = {}
const cleanup: (() => Promise<unknown>)[] = []

function keysOf(o: object) {
  return Object.keys(o).sort()
}

function allKeys(v: unknown, out: string[] = []): string[] {
  if (Array.isArray(v)) v.forEach((x) => allKeys(x, out))
  else if (v && typeof v === 'object') {
    for (const [k, x] of Object.entries(v)) {
      out.push(k)
      allKeys(x, out)
    }
  }
  return out
}

/** Всё, что не должно появиться ни в отчёте, ни в выгрузке менеджера: чужие клиенты и внутренности стенда. */
function foreignMarkers() {
  const partners = Object.values(stand.partners).flatMap((p) => [p.id, p.endpoint_key, p.token])
  return [
    ids.otherCampaignName, ids.otherAdvName, ids.otherCampaignId, ids.otherAdvId,
    ids.mgr2CampaignName, ids.mgr2CampaignId, ids.mgr2AdvId,
    stand.campaign_id, stand.line_item_id, stand.creative_id, ADMIN_EMAIL, `ssp-A`, `ssp-B`, `ssp-E`,
    ...partners,
  ].filter(Boolean)
}

function assertNoMarkers(label: string, text: string, markers: string[]) {
  for (const m of markers) expect(text.includes(m), `${label}: найден чужой/внутренний маркер «${m.slice(0, 40)}»`).toBe(false)
}

async function publicReport(token: string) {
  const r = await fetch(`${BACKEND}/share/public/${token}?hours=720`)
  return { status: r.status, text: await r.text() }
}

test.beforeAll(async () => {
  await api.admin.login()
  const mk = async (suffix: string, role: string, perms: object = {}) => {
    const email = `${tag.replace(/\s+/g, '-')}-${suffix}@stand.centraldsp.dev`
    const u = await api.admin.call('POST', '/users', { email, name: `${tag} ${suffix}`, password: PW, role, permissions: perms })
    cleanup.push(() => api.admin.call('PATCH', `/users/${u.id}`, { status: 'blocked' }, [200, 404]))
    return { email, id: u.id as string }
  }
  const mgr = await mk('mgr', 'manager')
  const other = await mk('other', 'manager')
  const client = await mk('client', 'client')
  ids.mgrId = mgr.id
  await api.mgr.login(mgr.email, PW)
  await api.other.login(other.email, PW)
  await api.client.login(client.email, PW)

  const own1 = await api.mgr.call('POST', '/advertisers', { name: `${tag} own adv one`, currency: 'RUB' })
  const own2 = await api.mgr.call('POST', '/advertisers', { name: `${tag} own adv two`, currency: 'RUB' })
  const c1 = await api.mgr.call('POST', '/campaigns', { advertiser_id: own1.id, name: `${tag} OWN-ONE camp`, daily_budget: 100, total_budget: 1000 })
  const c2 = await api.mgr.call('POST', '/campaigns', { advertiser_id: own2.id, name: `${tag} OWN-TWO camp`, daily_budget: 100, total_budget: 1000 })
  Object.assign(ids, { adv1: own1.id, adv2: own2.id, camp1: c1.id, camp2: c2.id, camp1Name: c1.name, camp2Name: c2.name })

  const oadv = await api.other.call('POST', '/advertisers', { name: `${tag} FOREIGN adv`, currency: 'RUB' })
  const oc = await api.other.call('POST', '/campaigns', { advertiser_id: oadv.id, name: `${tag} FOREIGN camp`, daily_budget: 100, total_budget: 1000 })
  Object.assign(ids, { otherAdvId: oadv.id, otherAdvName: oadv.name, otherCampaignId: oc.id, otherCampaignName: oc.name })
})

test.afterAll(async () => {
  for (const fn of cleanup.splice(0)) await fn().catch(() => undefined)
})

test('ACC-07: публичный отчёт и CSV отдают только разрешённые данные (менеджер, клиент, гость)', async ({ browser }, testInfo) => {
  test.setTimeout(120_000)
  const markers = foreignMarkers()

  // 1. Публичный отчёт по ссылке, ограниченной одним рекламодателем.
  const link1 = await api.mgr.call('POST', '/share/links', { name: `${tag} link one`, advertiser_id: ids.adv1 })
  const link2 = await api.mgr.call('POST', '/share/links', { name: `${tag} link all` })
  const rep1 = await publicReport(link1.token)
  expect(rep1.status).toBe(200)
  const j1 = JSON.parse(rep1.text)
  expect(keysOf(j1), 'верхний уровень публичного отчёта').toEqual(TOP_KEYS)
  expect(keysOf(j1.summary), 'summary').toEqual(SUMMARY_KEYS)
  expect(keysOf(j1.brand), 'brand').toEqual(BRAND_KEYS)
  for (const c of j1.campaigns) expect(keysOf(c), 'campaign').toEqual(CAMPAIGN_KEYS)
  for (const s of j1.series) expect(keysOf(s), 'series').toEqual(SERIES_KEYS)
  const bad = allKeys(j1).filter((k) => FORBIDDEN_KEY.test(k))
  expect(bad, `внутренние поля в публичном отчёте: ${bad.join(',')}`).toEqual([])
  assertNoMarkers('публичный отчёт (один рекламодатель)', rep1.text, markers)
  const names1 = j1.campaigns.map((c: { name: string }) => c.name)
  expect(names1).toContain(ids.camp1Name)
  expect(names1, 'ссылка на одного рекламодателя не показывает второго').not.toContain(ids.camp2Name)
  expect(rep1.text.includes(ids.adv2), 'id второго рекламодателя не в отчёте').toBe(false)

  const rep2 = await publicReport(link2.token)
  expect(rep2.status).toBe(200)
  const names2 = JSON.parse(rep2.text).campaigns.map((c: { name: string }) => c.name)
  expect(names2).toEqual(expect.arrayContaining([ids.camp1Name, ids.camp2Name]))
  assertNoMarkers('публичный отчёт (все рекламодатели менеджера)', rep2.text, markers)

  // 2. Браузер: страница публичного отчёта без входа в кабинет.
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } })
  const page = await context.newPage()
  const apiBodies: string[] = []
  page.on('response', async (r) => {
    if (r.url().includes('/share/public/')) apiBodies.push(await r.text().catch(() => ''))
  })
  await page.goto(`${FRONTEND}/share/${link2.token}`)
  try {
    await expect(page.getByText(ids.camp1Name).first()).toBeVisible({ timeout: 20_000 })
  } catch (e) {
    await page.screenshot({ path: testInfo.outputPath('acc07-public-page.png'), fullPage: true })
    throw e
  }
  const bodyText = await page.locator('body').innerText()
  assertNoMarkers('страница публичного отчёта', bodyText, markers)
  expect(apiBodies.length, 'страница запросила /share/public').toBeGreaterThan(0)
  for (const b of apiBodies) assertNoMarkers('ответ API странице публичного отчёта', b, markers)
  await context.close()

  // 3. Журнал действий: только admin. Контроль у админа, отказ у остальных.
  const adminCsv = await api.admin.raw('GET', '/audit/log.csv')
  expect(adminCsv.status, 'контроль: у админа выгрузка журнала есть').toBe(200)
  expect(adminCsv.contentType).toContain('text/csv')
  console.log(`ACC-07: журнал у админа, строк ${adminCsv.text.split('\n').length - 1}`)

  // 4. Гость-viewer, созданный менеджером для рекламодателя 1.
  const guestEmail = `${tag.replace(/\s+/g, '-')}-guest@stand.centraldsp.dev`
  await api.mgr.call('POST', '/share/guests', { email: guestEmail, password: PW, name: `${tag} guest`, advertiser_id: ids.adv1 })
  await api.guest.login(guestEmail, PW)

  const roles: [string, Api][] = [['manager', api.mgr], ['client без флагов', api.client], ['guest viewer', api.guest]]
  for (const [role, who] of roles) {
    for (const path of ['/audit/log.csv', '/audit/log']) {
      const r = await who.raw('GET', path)
      expect(r.status, `${role}: ${path} должен быть закрыт`).toBe(403)
      assertNoMarkers(`${role}: ${path} (тело отказа)`, r.text, markers)
    }
    for (const dim of ['domain', 'ssp']) {
      const r = await who.raw('GET', `/scoring/report.csv?dimension=${dim}`)
      console.log(`ACC-07: ${role}, scoring CSV ${dim}: HTTP ${r.status}, ${r.text.split('\n').length - 1} строк`)
      expect([200, 403], `${role}: выгрузка скоринга ${dim}`).toContain(r.status)
      assertNoMarkers(`${role}: scoring CSV ${dim}`, r.text, markers)
    }
  }
  const post = await api.client.raw('POST', '/share/links', { name: `${tag} by client` })
  expect(post.status, 'клиент без can_share_stats не создаёт ссылки').toBe(403)
  const guestPost = await api.guest.raw('POST', '/share/links', { name: `${tag} by guest` })
  expect(guestPost.status, 'гость не создаёт ссылки').toBe(403)

  // 5. Выгрузка по чужому campaign_id: отказ; по своему: 200 без чужих данных.
  for (const [label, id] of [['кампания админа', stand.campaign_id], ['кампания другого менеджера', ids.otherCampaignId]] as const) {
    for (const dim of ['domain', 'ssp']) {
      const r = await api.mgr.raw('GET', `/scoring/report.csv?dimension=${dim}&campaign_id=${id}`)
      expect([403, 404], `менеджер: CSV по чужому campaign_id (${label}, ${dim}) отклонён`).toContain(r.status)
    }
  }
  const own = await api.mgr.raw('GET', `/scoring/report.csv?dimension=ssp&campaign_id=${ids.camp1}`)
  expect(own.status, 'менеджер: CSV по своей кампании').toBe(200)
  expect(own.text.charCodeAt(0), 'BOM для Excel').toBe(0xfeff)
  assertNoMarkers('менеджер: CSV по своей кампании', own.text, markers)

  // 6. Контроль детектора: у админа та же выгрузка по кампании стенда существует (и маркеры были бы найдены).
  const adminOwn = await api.admin.raw('GET', `/scoring/report.csv?dimension=ssp&campaign_id=${stand.campaign_id}`)
  expect(adminOwn.status, 'контроль: админ выгружает кампанию стенда').toBe(200)
  console.log(`ACC-07: контроль, у админа по кампании стенда ${adminOwn.text.split('\n').length - 1} строк SSP-разреза (если 1, на стенде нет событий и проверка данных в строках вакуумна)`)

  // 7. Отзыв ссылки: публичный отчёт перестаёт открываться, тело не раскрывает данные.
  await api.mgr.call('DELETE', `/share/links/${link1.id}`)
  const revoked = await publicReport(link1.token)
  expect(revoked.status, 'отозванная ссылка').toBe(404)
  assertNoMarkers('отозванная ссылка', revoked.text, [ids.camp1Name, ...markers])
  await api.mgr.call('DELETE', `/share/links/${link2.id}`)
})
