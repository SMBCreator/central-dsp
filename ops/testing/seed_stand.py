#!/usr/bin/env python3
"""Засев ИЗОЛИРОВАННОГО тестового стенда для имитатора SSP (только stdlib).

    CENTRALDSP_TEST_MODE=1 python ops/testing/seed_stand.py \\
        --api-url http://127.0.0.1:18000 --allow-host 127.0.0.1 \\
        --out /tmp/cdsp-stand.json

Создаёт через публичный API (как менеджер в кабинете), всё с меткой run_id в имени:
  - рекламодатель с пополнением через /billing/deposit, кампания, line item (гео RU, CPM 50), контрагенты и договор ОРД;
  - креатив banner 300x250 от администратора (approved + erid сразу), кампания active;
  - SSP-партнёры: A и B (testing, токен), C (токен, затем paused), D (allowlist 198.51.100.7),
    E (qps_limit=3).

Нужен dev-стенд: mock-ОРД (APP_ENV!=production) и пустая БД (первый пользователь =
superadmin) либо --admin-email/--admin-password существующего администратора.
Токены партнёров пишутся только в --out (вне репозитория) и не печатаются.

Exit: 0 OK, 1 шаг API не прошёл, 2 guard/аргументы.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

PW = "Stand-Seed-Pass-2026!"


class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.cookie = ""

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "Origin": self.base}
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                status, raw, hdrs = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, raw, hdrs = e.code, e.read(), e.headers
        # Cookie сессии Secure: на http-стенде переносим её вручную из Set-Cookie.
        for v in hdrs.get_all("Set-Cookie") or []:
            if v.startswith("cdsp_session="):
                self.cookie = v.split(";", 1)[0]
        if status not in ok:
            raise SystemExit(f"FAIL {method} {path}: HTTP {status} {raw[:300]!r}")
        return json.loads(raw) if raw else None


def seed(api, run_id, admin_email=None, admin_password=None):
    if admin_email:
        api.call("POST", "/auth/login", {"email": admin_email, "password": admin_password})
    else:
        api.call("POST", "/auth/register", {"email": f"stand-admin-{run_id}@stand.centraldsp.dev",
                                            "password": PW, "name": f"stand {run_id}"})
        api.call("POST", "/auth/login", {"email": f"stand-admin-{run_id}@stand.centraldsp.dev", "password": PW})
    me = api.call("GET", "/auth/me")
    if me.get("role") not in ("admin", "superadmin"):
        raise SystemExit(f"FAIL нужен admin/superadmin, получено {me.get('role')!r} (БД не пустая? задайте --admin-email)")

    tag = f"cdsp-test {run_id}"
    adv = api.call("POST", "/advertisers", {"name": f"{tag} adv", "currency": "RUB"})
    # Деньги только через ledger (M-01); ключ идемпотентности = повторный засев не удвоит баланс.
    api.call("POST", "/billing/deposit", {"advertiser_id": adv["id"], "amount": 100000,
                                          "description": f"{tag} seed", "idempotency_key": f"seed-{run_id}"})
    # Цепочка ОРД режима «свои товары»: рекламодатель -> исполнительский договор -> наша ОРС (is_self).
    cp_adv = api.call("POST", "/ord/counterparties", {"name": f"ООО Тест {run_id}", "inn": "7707083893",
                                                      "ogrn": "1027700132195", "role": "advertiser",
                                                      "address": "Москва"})
    cp_ors = api.call("POST", "/ord/counterparties", {"name": f"Central DSP {run_id}", "inn": "7701234567",
                                                      "role": "ors", "is_self": True})
    for cp in (cp_adv, cp_ors):
        api.call("POST", f"/ord/counterparties/{cp['id']}/register")
    ct = api.call("POST", "/ord/contracts", {"client_id": cp_adv["id"], "contractor_id": cp_ors["id"],
                                             "number": f"T-{run_id}", "signed_at": "2026-08-01", "amount": 100000})
    api.call("POST", f"/ord/contracts/{ct['id']}/register")
    camp = api.call("POST", "/campaigns", {"advertiser_id": adv["id"], "name": f"{tag} camp",
                                           "daily_budget": 5000, "total_budget": 50000,
                                           "start_date": "2026-01-01", "end_date": "2030-12-31",
                                           "kktu_code": "1.1", "ord_mode": "self",
                                           "counterparty_id": cp_adv["id"], "executive_contract_id": ct["id"]})
    api.call("POST", f"/campaigns/{camp['id']}/ord-chain/confirm")
    li = api.call("POST", "/line-items", {"campaign_id": camp["id"], "name": f"{tag} li", "bid_price": 50,
                                          "daily_budget": 2000, "targeting": {"geo_countries": ["RU"]}})
    api.call("PATCH", f"/line-items/{li['id']}", {"status": "active"})
    cr = api.call("POST", "/creatives", {
        "campaign_id": camp["id"], "line_item_id": li["id"], "type": "banner", "width": 300, "height": 250,
        "name": f"{tag} banner", "asset_url": "https://stand.centraldsp.example/uploads/test-300x250.png",
        "click_url": "https://example.com/landing?utm_source=cdsp", "counterparty_id": cp_adv["id"],
        "kktu_code": "1.1"})
    if cr.get("status") != "approved" or not cr.get("erid"):
        raise SystemExit(f"FAIL креатив не approved+erid: status={cr.get('status')} ord={cr.get('ord')}")
    api.call("PATCH", f"/campaigns/{camp['id']}", {"status": "active"})

    partners = {}
    # D: IP allowlist на адрес из TEST-NET-2 (SSP-06); E: qps_limit=3 (SSP-08).
    specs = (("A", "testing", {}), ("B", "testing", {}), ("C", "paused", {}),
             ("D", "testing", {"ip_whitelist": ["198.51.100.7/32"]}), ("E", "testing", {"qps_limit": 3}))
    for name, final_status, extra in specs:
        p = api.call("POST", "/supply-partners", {"name": f"{tag} ssp-{name}", "currency": "RUB",
                                                  "billing_event": "burl", "qps_limit": 1000, **extra})
        tok = api.call("POST", f"/supply-partners/{p['id']}/token")["token"]
        api.call("PATCH", f"/supply-partners/{p['id']}", {"status": "testing"})
        if final_status != "testing":
            api.call("PATCH", f"/supply-partners/{p['id']}", {"status": final_status})
        partners[name] = {"id": p["id"], "endpoint_key": p["endpoint_key"], "token": tok, "status": final_status,
                          **extra}
    return {"run_id": run_id, "campaign_id": camp["id"], "creative_id": cr["id"], "erid": cr["erid"],
            "line_item_id": li["id"], "partners": partners}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-url", required=True, help="backend без /api-префикса (http://127.0.0.1:18000) или https://HOST/api")
    p.add_argument("--allow-host", action="append", default=[])
    p.add_argument("--run-id", default=time.strftime("%Y%m%d%H%M%S"))
    p.add_argument("--admin-email")
    p.add_argument("--admin-password", default=os.environ.get("CDSP_STAND_ADMIN_PASSWORD", ""))
    p.add_argument("--out", required=True, help="JSON с endpoint_key/токенами; держите вне репозитория")
    a = p.parse_args(argv)
    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        print("guard: задайте CENTRALDSP_TEST_MODE=1", file=sys.stderr)
        return 2
    host = urlparse(a.api_url).hostname or ""
    if host not in a.allow_host:
        print(f"guard: хост {host!r} не входит в --allow-host {a.allow_host}", file=sys.stderr)
        return 2
    out = Path(a.out).resolve()
    if Path(__file__).resolve().parents[2] in out.parents:
        print("guard: --out внутри репозитория запрещён (там токены)", file=sys.stderr)
        return 2
    try:
        res = seed(Api(a.api_url), a.run_id, a.admin_email, a.admin_password)
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 1
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(out, 0o600)
    print(f"OK run_id={res['run_id']} campaign={res['campaign_id']} creative={res['creative_id']} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
