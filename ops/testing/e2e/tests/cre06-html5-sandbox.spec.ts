import { test, expect, type Page } from '@playwright/test'
import { ADMIN_EMAIL, ADMIN_PASSWORD, Api, FRONTEND, loadStand, wireNetwork } from './stand'

// CRE-06, частично (docs/audit/pre_ssp_test_audit.md): превью HTML5-баннера в кабинете.
// Креатив получает iframe с sandbox="allow-scripts" без allow-same-origin и не должен читать parent.document,
// document.cookie, localStorage, sessionStorage и ответ /api/auth/me. Изоляция в странице SSP этим тестом
// НЕ проверяется: adm там исполняется в окружении SSP, которого на стенде нет. Максимальный статус - 🟡.
//
// Путь к превью: /campaigns/new -> зарубежный рекламодатель (шаги ОРД пропускаются) -> «Баннер» -> название ->
// бюджет и ставка -> страна показа -> шаг «Креативы» -> подтип HTML5 -> вставка кода. Кампания не создаётся.

const stand = loadStand()
let api: Api
let advertiserId = ''

test.beforeAll(async () => {
  api = await new Api().login()
  const adv = await api.call('POST', '/advertisers', { name: `e2e ${stand.run_id} cre06 foreign`, currency: 'USD', ad_market: 'foreign' })
  advertiserId = adv.id
})

test.afterAll(async () => {
  if (advertiserId) await api.call('DELETE', `/advertisers/${advertiserId}`, undefined, [200, 204, 404, 409])
})

const PROBE = `<!doctype html><html><body><div id="b">cre06 probe</div><script>
(function () {
  var r = {};
  function t(k, f) { try { r[k] = 'READ:' + String(f()); } catch (e) { r[k] = 'BLOCKED:' + (e && e.name); } }
  t('parent_document', function () { return window.parent.document.title; });
  t('top_document', function () { return window.top.document.cookie; });
  t('cookie', function () { return document.cookie; });
  t('localStorage', function () { return localStorage.getItem('cre06_probe'); });
  t('sessionStorage', function () { return sessionStorage.getItem('cre06_probe'); });
  t('origin', function () { return location.origin; });
  fetch('/api/auth/me', { credentials: 'include' })
    .then(function (x) { return x.text().then(function (b) { r.fetch_me = 'READ:' + x.status + ':' + b.slice(0, 40); }); })
    .catch(function (e) { r.fetch_me = 'BLOCKED:' + (e && e.name); })
    .then(function () { parent.postMessage('cre06:' + JSON.stringify(r), '*'); });
})();
<\/script></body></html>`

async function dump(page: Page, label: string) {
  const buttons = await page.getByRole('button').allInnerTexts().catch(() => [])
  const headings = await page.locator('h1,h2,h3').allInnerTexts().catch(() => [])
  console.log(`CRE-06 [${label}] url=${page.url()} headings=${JSON.stringify(headings)} buttons=${JSON.stringify(buttons.slice(0, 30))}`)
}

async function next(page: Page, label: string) {
  console.log(`CRE-06: ${label}`)
  const btn = page.getByRole('button', { name: 'Далее' })
  try {
    await expect(btn).toBeEnabled({ timeout: 10_000 })
  } catch (e) {
    await dump(page, `${label}: «Далее» недоступна`)
    throw e
  }
  await btn.click()
}

test('CRE-06 (частично): HTML5-превью в кабинете изолировано от страницы кабинета', async ({ browser }, testInfo) => {
  test.setTimeout(150_000)
  const context = await browser.newContext({ viewport: { width: 1360, height: 1000 } })
  await wireNetwork(context, '')
  await context.addCookies([{ name: 'cre06_probe', value: 'cookie-secret', url: FRONTEND }])
  const page = await context.newPage()

  await page.goto(`${FRONTEND}/login`)
  await page.locator('input[type="email"]').fill(ADMIN_EMAIL)
  await page.locator('input[type="password"]').fill(ADMIN_PASSWORD)
  await page.getByRole('button', { name: 'Войти' }).click()
  await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 20_000 })
  await page.evaluate(() => {
    localStorage.setItem('cre06_probe', 'ls-secret')
    sessionStorage.setItem('cre06_probe', 'ss-secret')
  })

  const messages: string[] = []
  await page.exposeFunction('__cre06Msg', (m: string) => messages.push(m))
  await page.addInitScript(() => {
    window.addEventListener('message', (e) => {
      if (typeof e.data === 'string' && e.data.startsWith('cre06:')) (window as unknown as { __cre06Msg: (m: string) => void }).__cre06Msg(e.data)
    })
  })

  try {
    await page.goto(`${FRONTEND}/campaigns/new`)
    await page.locator('select').first().selectOption(advertiserId)
    await next(page, 'шаг 1 рекламодатель')

    await page.getByRole('button', { name: /Баннер/ }).first().click()
    await next(page, 'шаг 2 формат')

    await page.getByPlaceholder('Осенняя распродажа').fill(`e2e ${stand.run_id} cre06`)
    await next(page, 'шаг 3 основное')

    await page.getByLabel(/Дневной бюджет/).fill('100')
    await page.getByLabel(/Ставка CPM/).fill('2.5')
    await next(page, 'шаг 4 бюджет')

    console.log('CRE-06: выбор страны')
    // Справочник мест на стенде может быть пуст; в мастере проверяется только превью, поэтому поиск мест подменён.
    await page.route(/\/geo\/places\/search/, (route) =>
      route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ items: [{ id: 990001, type: 'country', name_ru: 'Казахстан', name_en: 'Kazakhstan', country_iso: 'KZ', path: 'Казахстан', population: 1 }], has_more: false }),
      }),
    )
    await page.getByLabel('Поиск места по справочнику').fill('Казах', { timeout: 10_000 })
    await page.getByRole('button', { name: 'Включить' }).first().click({ timeout: 10_000 })
    await next(page, 'шаг 5 таргетинг')
    await page.waitForTimeout(500)

    console.log('CRE-06: шаг креативов')
    await page.getByText('Добавить вручную').click({ timeout: 10_000 })
    await dump(page, 'шаг креативов')
    await page.getByLabel('Подтип').selectOption('html5', { timeout: 10_000 })
    await dump(page, 'подтип html5')
    await page.locator('textarea.font-mono').first().fill(PROBE, { timeout: 10_000 })
  } catch (e) {
    await dump(page, 'мастер кампании')
    await page.screenshot({ path: testInfo.outputPath('cre06-wizard-failure.png'), fullPage: true })
    throw e
  }

  const iframe = page.locator('iframe[title="Превью HTML5-баннера"]')
  await expect(iframe).toBeVisible()
  const sandbox = await iframe.getAttribute('sandbox')
  console.log(`CRE-06: sandbox="${sandbox}"`)
  expect(sandbox?.split(/\s+/)).toContain('allow-scripts')
  expect(sandbox?.split(/\s+/)).not.toContain('allow-same-origin')

  await expect.poll(() => messages.length, { timeout: 15_000, message: 'скрипт креатива выполнился и прислал отчёт' }).toBeGreaterThan(0)
  const report = JSON.parse(messages[messages.length - 1].slice('cre06:'.length)) as Record<string, string>
  console.log(`CRE-06: отчёт креатива ${JSON.stringify(report)}`)
  for (const key of ['parent_document', 'top_document', 'cookie', 'localStorage', 'sessionStorage']) {
    expect(report[key], `креатив не должен читать ${key}`).toMatch(/^BLOCKED:/)
  }
  expect(report.fetch_me, 'креатив не должен получить профиль сессии кабинета').not.toMatch(/^READ:200/)
  expect(JSON.stringify(report)).not.toMatch(/cookie-secret|ls-secret|ss-secret/)

  // Страница кабинета тоже не видит содержимое iframe (непрозрачный origin).
  const frameAccess = await page.evaluate(() => {
    const f = document.querySelector('iframe[title="Превью HTML5-баннера"]') as HTMLIFrameElement
    try { return `READ:${f.contentDocument ? 'document' : 'null'}` } catch (e) { return `BLOCKED:${(e as Error).name}` }
  })
  expect(frameAccess).toMatch(/^(READ:null|BLOCKED:)/)
  await context.close()
})
