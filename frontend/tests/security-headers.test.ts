import { describe, expect, it } from "vitest"

import nextConfig from "../next.config"

describe("заголовки ответа frontend (F-23)", () => {
  it("не отдаёт X-Powered-By", () => {
    expect(nextConfig.poweredByHeader).toBe(false)
  })

  it("сохраняет защитные заголовки на всех путях", async () => {
    const [rule] = await nextConfig.headers!()
    expect(rule.source).toBe("/(.*)")
    expect(rule.headers.map((h) => h.key)).toEqual(
      expect.arrayContaining(["X-Content-Type-Options", "Referrer-Policy", "Strict-Transport-Security", "X-Frame-Options"]),
    )
  })
})
