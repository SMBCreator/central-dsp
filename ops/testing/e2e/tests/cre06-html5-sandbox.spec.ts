import { test, expect, type Page } from '@playwright/test'
import { ADMIN_EMAIL, ADMIN_PASSWORD, Api, FRONTEND, LANDING_HOST, loadStand, wireNetwork } from './stand'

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
const controlMessages: string[] = []

test.beforeAll(async () => {
  api = await new Api().login()
  const adv = await api.call('POST', '/advertisers', { name: `e2e ${stand.run_id} cre06 foreign`, currency: 'USD', ad_market: 'foreign' })
  advertiserId = adv.id
})

test.afterAll(async () => {
  if (advertiserId) await api.call('DELETE', `/advertisers/${advertiserId}`, undefined, [200, 204, 404, 409])
})

const probeHtml = (prefix: string) => `<!doctype html><html><body><div id="b">cre06 probe</div><script>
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
    .then(function () { parent.postMessage('${prefix}:' + JSON.stringify(r), '*'); });
})();
<\/script></body></html>`
const PROBE = probeHtml('cre06')

/**
 * Контроль детектора: тот же скрипт в iframe БЕЗ sandbox (srcdoc наследует origin кабинета) обязан прочитать значения.
 * Если контроль ничего не читает, «BLOCKED» в основной проверке ничего не доказывает.
 */
async function controlWithoutSandbox(page: Page) {
  const before = controlMessages.length
  await page.evaluate((html) => {
    const f = document.createElement('iframe')
    f.id = 'cre06-control'
    f.srcdoc = html
    f.style.display = 'none'
    document.body.appendChild(f)
  }, probeHtml('cre06ctl'))
  await expect.poll(() => controlMessages.length, { timeout: 15_000, message: 'контроль: скрипт без sandbox выполнился' }).toBeGreaterThan(before)
  const r = JSON.parse(controlMessages[controlMessages.length - 1].slice('cre06ctl:'.length)) as Record<string, string>
  console.log(`CRE-06 контроль (iframe без sandbox): ${JSON.stringify(r)}`)
  expect(r.localStorage, 'контроль: без sandbox скрипт читает localStorage').toBe('READ:ls-secret')
  expect(r.sessionStorage, 'контроль: без sandbox скрипт читает sessionStorage').toBe('READ:ss-secret')
  expect(r.cookie, 'контроль: без sandbox скрипт читает cookie').toContain('cookie-secret')
  expect(r.parent_document, 'контроль: без sandbox скрипт читает parent.document').toMatch(/^READ:/)
  expect(r.fetch_me, 'контроль: без sandbox скрипт получает профиль сессии').toMatch(/^READ:200/)
  await page.evaluate(() => document.getElementById('cre06-control')?.remove())
}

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
  await page.exposeFunction('__cre06Msg', (m: string) => {
    messages.push(m)
    if (m.startsWith('cre06ctl:')) controlMessages.push(m)
  })
  await page.addInitScript(() => {
    window.addEventListener('message', (e) => {
      if (typeof e.data === 'string' && e.data.startsWith('cre06')) (window as unknown as { __cre06Msg: (m: string) => void }).__cre06Msg(e.data)
    })
  })

  try {
    await page.goto(`${FRONTEND}/campaigns/new`)
    await controlWithoutSandbox(page)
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

  await expect.poll(() => messages.filter((m) => m.startsWith('cre06:')).length, { timeout: 15_000, message: 'скрипт креатива выполнился и прислал отчёт' }).toBeGreaterThan(0)
  const probeMessages = messages.filter((m) => m.startsWith('cre06:'))
  const report = JSON.parse(probeMessages[probeMessages.length - 1].slice('cre06:'.length)) as Record<string, string>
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

// Те же скрипты, но на экранах /creatives и /moderation, где креатив показывает CreativePreviewModal.
// По коду (frontend/components/creative-preview.tsx) баннер там рисуется как <img src=asset_url>, а html_snippet
// не используется: iframe нет, скрипт креатива исполняться не должен. Тест проверяет это на живой странице:
// за окно ожидания от креатива нет ни одного сообщения, нет iframe с его кодом, модалка (если открывается) не
// содержит его текста. Контроль: скрипт без sandbox на той же странице сообщает о себе, так что молчание креатива
// не объясняется сломанным приёмником.
test('CRE-06 (частично): HTML5-креатив не исполняется на /creatives и /moderation', async ({ browser }, testInfo) => {
  test.setTimeout(120_000)
  const list = await api.call('GET', `/creatives?campaign_id=${stand.campaign_id}`)
  const seed = list.find((c: { id: string }) => c.id === stand.creative_id)
  const created: string[] = []
  const names = { live: `e2e ${stand.run_id} cre06 html5 live`, pending: `e2e ${stand.run_id} cre06 html5 pending` }
  for (const [key, status] of [['live', undefined], ['pending', 'pending']] as const) {
    const cr = await api.call('POST', '/creatives', {
      campaign_id: stand.campaign_id,
      line_item_id: stand.line_item_id,
      name: names[key],
      type: 'banner',
      subtype: 'html5',
      width: 300,
      height: 250,
      html_snippet: probeHtml(`cre06list${key}`).replace('cre06 probe', `cre06 list marker ${key}`),
      click_url: `https://${LANDING_HOST}/landing?utm_source=cdsp`,
      counterparty_id: seed.counterparty_id,
      kktu_code: seed.kktu_code,
    })
    created.push(cr.id)
    if (status) await api.call('PATCH', `/creatives/${cr.id}`, { status })
  }

  const context = await browser.newContext({ viewport: { width: 1360, height: 1000 } })
  await wireNetwork(context, '')
  await context.addCookies([{ name: 'cre06_probe', value: 'cookie-secret', url: FRONTEND }])
  const page = await context.newPage()
  const messages: string[] = []
  await page.exposeFunction('__cre06Msg', (m: string) => {
    messages.push(m)
    if (m.startsWith('cre06ctl:')) controlMessages.push(m)
  })
  await page.addInitScript(() => {
    window.addEventListener('message', (e) => {
      if (typeof e.data === 'string' && e.data.startsWith('cre06')) (window as unknown as { __cre06Msg: (m: string) => void }).__cre06Msg(e.data)
    })
  })
  try {
    await page.goto(`${FRONTEND}/login`)
    await page.locator('input[type="email"]').fill(ADMIN_EMAIL)
    await page.locator('input[type="password"]').fill(ADMIN_PASSWORD)
    await page.getByRole('button', { name: 'Войти' }).click()
    await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 20_000 })
    await page.evaluate(() => {
      localStorage.setItem('cre06_probe', 'ls-secret')
      sessionStorage.setItem('cre06_probe', 'ss-secret')
    })

    for (const [screen, name] of [['creatives', names.live], ['moderation', names.pending]] as const) {
      await page.goto(`${FRONTEND}/${screen}`)
      await controlWithoutSandbox(page)
      const thumb = page.getByRole('button', { name: `Открыть креатив «${name}» в полном размере` })
      const found = await thumb.first().waitFor({ state: 'visible', timeout: 15_000 }).then(() => true, () => false)
      console.log(`CRE-06 ${screen}: миниатюра HTML5-креатива «${name}» ${found ? 'есть, открываю превью' : 'НЕ найдена (превью недоступно)'}`)
      if (found) {
        await thumb.first().click()
        await expect(page.getByRole('dialog')).toBeVisible()
      }
      await page.waitForTimeout(5_000)
      const iframes = await page.locator('iframe').evaluateAll((els) => els.map((e) => ({ title: e.getAttribute('title'), sandbox: e.getAttribute('sandbox'), srcdoc: (e.getAttribute('srcdoc') || '').slice(0, 80) })))
      console.log(`CRE-06 ${screen}: iframe на странице ${JSON.stringify(iframes)}`)
      expect(iframes.filter((f) => f.srcdoc.includes('cre06') || f.title === 'Превью HTML5-баннера'), `${screen}: нет iframe с кодом креатива`).toEqual([])
      const text = await page.locator('body').innerText()
      expect(text.includes('cre06 list marker'), `${screen}: html_snippet не выводится в страницу`).toBe(false)
      const fromCreatives = messages.filter((m) => m.startsWith('cre06list'))
      expect(fromCreatives, `${screen}: скрипт креатива не исполнялся (сообщений от него нет)`).toEqual([])
      if (found) await page.keyboard.press('Escape')
    }
  } catch (e) {
    await page.screenshot({ path: testInfo.outputPath('cre06-lists-failure.png'), fullPage: true })
    throw e
  } finally {
    for (const id of created) await api.call('PATCH', `/creatives/${id}`, { status: 'archived' }, [200, 404])
    await context.close()
  }
})
