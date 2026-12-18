import { Api, loadStand } from './stand'

// Креатив засева (seed_stand.py) выводим из торгов: тесты создают свои креативы и ждут именно их в ставке.
// Этот шаг стоит в конце stand.yml, остальные проверки стенда к этому моменту уже прошли.
export default async function globalSetup() {
  if (process.env.E2E_PHASE) return
  const stand = loadStand()
  const api = await new Api().login()
  await api.call('PATCH', `/creatives/${stand.creative_id}`, { status: 'archived' })
}
