#!/usr/bin/env python3
"""Раздел D (кампании и таргетинг): TGT-01, TGT-02, TGT-12, TGT-13, TGT-14 на изолированном стенде.

Имитатор SSP (запросы test=1, деньги не двигаются) + изменения через публичный API кабинета:
каждый сценарий меняет кампанию и смотрит, как отвечают ВСЕ реплики bidder. Сценарии работают
на собственной кампании (seed_stand.seed с run_id "<run>t"): остальные проверки не затрагиваются,
каждый шаг возвращает состояние.

  TGT-01  статусы кампании draft/paused/completed/archived -> no-bid, active -> ставка (на всех репликах)
  TGT-02  start_date/end_date относительно сегодняшней даты МСК (Europe/Moscow, F-11/#30); в evidence пишутся
          дата МСК, дата UTC БД и TimeZone БД
  TGT-12  пауза кампании доходит до bidder БЕЗ принудительного reload не позже PROPAGATION_DEADLINE_S
  (изоляция: кампания сценария таргетируется на KZ, пробы идут из KAZ - чужие RU-кампании стенда не мешают)
  TGT-13  таргетинг, статус креатива (approve) и суточный бюджет группы меняют ставки в тот же срок
          (бюджет проверяется на test=0: при test=1 резерв не делается)
  TGT-14  разрешённые и запрещённые SSP: ssp_allowlist группы (ID партнёров) и блок кампании на партнёра
          (optimizer_blocks): исключённый партнёр ставок не получает, соседний получает

    CENTRALDSP_TEST_MODE=1 CDSP_STAND_TEST0=1 RTB_API_TOKEN=… python ops/testing/stand_targeting.py \\
        --api-url http://127.0.0.1:18000 --bidder http://127.0.0.1:18090 --bidder http://127.0.0.1:18091 \\
        --dsn postgresql://…/…stand… --admin-email … --admin-password … --run-id r1 --json-out /tmp/tgt.json

Только loopback, имя БД содержит "stand". Exit: как run_suite.py (0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED).
"""
import argparse
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from seed_stand import Api, seed  # noqa: E402
from simclient import TOKEN_HEADER, http, make_bid_request  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# Контракт обновления фида: bidder перечитывает его раз в 30 с (feed.Config.Refresh); 5 с запас на загрузку.
PROPAGATION_DEADLINE_S = 35.0
SETTLE_DEADLINE_S = 20.0   # после принудительного reload состояние должно установиться быстро
POLL_S = 0.5
# Изоляция сценария: кампания таргетируется на Казахстан И на уникальный для запуска домен (domain_allowlist), пробы идут из
# KAZ с этим доменом. Чужие кампании стенда (RU) и кампании прошлых запусков (другой домен) на эти запросы не отвечают,
# поэтому «нет ставки» однозначно означает, что остановилась именно кампания сценария, а чужие кампании не затрагиваются.
ISOLATED_COUNTRY = "KZ"
ISOLATED_COUNTRY_A3 = "KAZ"
STAND_NOTE = "стенд"
INTERNAL_HEADER = "X-CentralDSP-Internal-Check"


class Fleet:
    """Реплики bidder + API + БД стенда для одного партнёра-имитатора."""

    def __init__(self, api, bidders, dsn, run_id, stand, internal_token):
        self.api, self.bidders, self.run_id, self.stand = api, bidders, run_id, stand
        self.internal_token = internal_token
        self.loop = asyncio.new_event_loop()
        import asyncpg

        self.db = self.loop.run_until_complete(asyncpg.connect(dsn))
        self.domain = f"{run_id}.tgt.example"
        self.campaign_id = stand["campaign_id"]
        self.li_id = stand["line_item_id"]
        self.creative_id = stand["creative_id"]

    # --- БД -------------------------------------------------------------------------------
    def fetch(self, sql, *args):
        return self.loop.run_until_complete(self.db.fetch(sql, *args))

    def val(self, sql, *args):
        return self.loop.run_until_complete(self.db.fetchval(sql, *args))

    def exec(self, sql, *args):
        return self.loop.run_until_complete(self.db.execute(sql, *args))

    def close(self):
        self.loop.run_until_complete(self.db.close())
        self.loop.close()

    # --- bidder ---------------------------------------------------------------------------
    def probe(self, bidder, partner="A", country=ISOLATED_COUNTRY_A3, test=1):
        """'bid' (200), 'no-bid' (204) или 'error:<код>'. test=0 резервирует бюджет (суточные лимиты работают
        только так) и двигает искусственные деньги стенда; test=1 бюджет не трогает."""
        p = self.stand["partners"][partner]
        req = make_bid_request(self.run_id)
        req["test"] = test
        req["device"]["geo"] = {"country": country}
        req["site"] = {"id": "tgt-site", "domain": self.domain, "page": f"https://{self.domain}/p"}
        status, _ = http("POST", f"{bidder}/rtb/bid/{p['endpoint_key']}", json.dumps(req).encode(),
                         {"Content-Type": "application/json", TOKEN_HEADER: p["token"]}, timeout=3.0)
        return {200: "bid", 204: "no-bid"}.get(status, f"error:{status}")

    def reload_all(self):
        for b in self.bidders:
            status, _ = http("POST", f"{b}/internal/feed/reload", None, {INTERNAL_HEADER: self.internal_token}, timeout=8.0)
            if status != 200:
                raise RuntimeError(f"feed reload на {b}: HTTP {status}")

    def wait_for(self, expect, deadline, partner="A", reload=False, test=1):
        """Ждёт, пока ВСЕ реплики ответят `expect`. -> (секунды, {реплика: последний ответ})."""
        t0 = time.monotonic()
        if reload:
            self.reload_all()
        while True:
            seen = {b: self.probe(b, partner, test=test) for b in self.bidders}
            if all(v == expect for v in seen.values()):
                return time.monotonic() - t0, seen
            if time.monotonic() - t0 > deadline:
                return None, seen
            time.sleep(POLL_S)

    # --- API кабинета ---------------------------------------------------------------------
    def targeting(self, **over):
        """Таргетинг группы сценария: изоляция (страна + домен запуска) плюс переопределения."""
        return {"geo_countries": [ISOLATED_COUNTRY], "domain_allowlist": [self.domain], **over}

    def patch_campaign(self, **fields):
        return self.api.call("PATCH", f"/campaigns/{self.campaign_id}", fields)

    def patch_li(self, **fields):
        return self.api.call("PATCH", f"/line-items/{self.li_id}", fields)


def _step(fleet, label, expect, *, deadline=SETTLE_DEADLINE_S, reload=True, partner="A"):
    """Один шаг сценария: (label, ожидание, секунды до установления, ok, увиденное)."""
    secs, seen = fleet.wait_for(expect, deadline, partner=partner, reload=reload)
    return {"step": label, "expect": expect, "seconds": None if secs is None else round(secs, 2),
            "ok": secs is not None, "seen": seen if secs is None else None}


def _verdict(rid, steps, ok_text, extra=None):
    bad = [s for s in steps if not s["ok"]]
    ev = {"steps": steps, **(extra or {})}
    if bad:
        return Result(rid, FAIL, f"{STAND_NOTE}: не выполнено {len(bad)} из {len(steps)}: "
                      + "; ".join(f"{s['step']} (ждали {s['expect']}, видели {s['seen']})" for s in bad[:4]), ev)
    return Result(rid, PASS, f"{STAND_NOTE}: {ok_text}", ev)


def tgt01_statuses(f):
    """Торгуется только активная кампания; проверка на каждой реплике."""
    steps = [_step(f, "baseline active", "bid")]
    for status in ("paused", "draft", "completed", "archived"):
        f.patch_campaign(status=status)
        steps.append(_step(f, f"status={status}", "no-bid"))
        f.patch_campaign(status="active")
        steps.append(_step(f, f"status=active после {status}", "bid"))
    return [_verdict("TGT-01", steps, "paused, draft, completed, archived -> no-bid на всех репликах, active -> ставка; "
                                      f"{len(steps)} шагов")]


MSK = ZoneInfo("Europe/Moscow")
BASE_START, BASE_END = "2026-01-01", "2030-12-31"


def msk_today(now=None):
    """Сегодняшняя дата по бизнес-дню платформы (Europe/Moscow); `now` - для проверки самого расчёта в selftest."""
    return (now or datetime.now(timezone.utc)).astimezone(MSK).date()


def tgt02_plan(today):
    """Шаги TGT-02: (подпись, изменения кампании, ожидание). `today` - дата МСК, от неё считаются все границы."""
    d = lambda x: x.isoformat()  # noqa: E731
    return [
        ("start_date=завтра МСК", {"start_date": d(today + timedelta(days=1))}, "no-bid"),
        ("start_date=сегодня МСК", {"start_date": d(today)}, "bid"),
        ("end_date=вчера МСК", {"start_date": BASE_START, "end_date": d(today - timedelta(days=1))}, "no-bid"),
        ("end_date=сегодня МСК", {"end_date": d(today)}, "bid"),
        ("start_date=end_date=сегодня МСК", {"start_date": d(today), "end_date": d(today)}, "bid"),
    ]


def feed_window_open(start, end, today_msk):
    """Правило фида после #30 (для проверки сценария в selftest): кампания в окне, если start <= сегодня МСК <= end."""
    return date.fromisoformat(start) <= today_msk <= date.fromisoformat(end)


def tgt02_dates(f):
    """Окно кампании по датам относительно сегодняшней даты МСК (после F-11 фид считает по Europe/Moscow, не по часам БД)."""
    today = msk_today()
    pg_utc = f.val("SELECT CURRENT_DATE")
    tz = f.val("SHOW TimeZone")
    pg_msk = f.val("SELECT (now() AT TIME ZONE 'Europe/Moscow')::date")
    steps = [_step(f, "baseline", "bid")]
    for label, fields, expect in tgt02_plan(today):
        f.patch_campaign(**fields)
        steps.append(_step(f, label, expect))
    f.patch_campaign(start_date=BASE_START, end_date=BASE_END)
    steps.append(_step(f, "восстановлено", "bid"))
    extra = {"msk_date_python": today.isoformat(), "msk_date_pg": pg_msk.isoformat(), "pg_timezone": tz,
             "pg_current_date": pg_utc.isoformat(), "utc_and_msk_dates_differ_now": pg_utc != today,
             "granularity": "день (campaigns.start_date/end_date - DATE); границы по секунде нет; граница 00:00 МСК: test_campaign_dates_msk_db (#30)"}
    if msk_today() != today:
        return [Result("TGT-02", NOT_TESTED, f"{STAND_NOTE}: во время сценария наступили новые сутки МСК, результат недостоверен, "
                       "повторите запуск", extra)]
    res = _verdict("TGT-02", steps, "кампания со start_date=end_date=сегодня МСК получает ставку, с end_date=вчера и start_date=завтра - "
                   "no-bid, на всех репликах", extra)
    if res.status == PASS:
        res.detail += (f". Дата МСК {today.isoformat()}, дата UTC БД {pg_utc.isoformat()}; гранулярность - день (DATE), "
                       "«граница секунды» неприменима, граница 00:00 МСК покрыта тестом #30")
    return [res]


def tgt12_pause_propagation(f):
    """Пауза дошла до bidder БЕЗ принудительного reload в срок контракта фида."""
    f.patch_campaign(status="active")
    base = _step(f, "baseline active", "bid")
    f.patch_campaign(status="paused")
    secs, seen = f.wait_for("no-bid", PROPAGATION_DEADLINE_S, reload=False)
    steps = [base, {"step": "пауза без reload", "expect": "no-bid", "seconds": None if secs is None else round(secs, 2),
                    "ok": secs is not None, "seen": seen if secs is None else None}]
    f.patch_campaign(status="active")
    steps.append(_step(f, "возврат в active", "bid"))
    return [_verdict("TGT-12", steps,
                     f"пауза дошла до всех реплик без reload за {steps[1]['seconds']} с (порог {PROPAGATION_DEADLINE_S:.0f} с = "
                     "тикер фида 30 с + 5 с запас)", {"deadline_s": PROPAGATION_DEADLINE_S})]


def tgt13_feed_updates(f):
    """Таргетинг группы, статус креатива и суточный бюджет группы доходят до bidder в срок контракта фида."""
    steps = [_step(f, "baseline", "bid")]
    # таргетинг: гео группы RU -> US; запрос из РФ перестаёт получать ставку (без reload)
    f.patch_li(targeting=f.targeting(geo_countries=["US"]))
    secs, seen = f.wait_for("no-bid", PROPAGATION_DEADLINE_S, reload=False)
    steps.append({"step": f"гео группы {ISOLATED_COUNTRY}->US (без reload)", "expect": "no-bid", "seconds": None if secs is None else round(secs, 2),
                  "ok": secs is not None, "seen": seen if secs is None else None})
    f.patch_li(targeting=f.targeting())
    secs, seen = f.wait_for("bid", PROPAGATION_DEADLINE_S, reload=False)
    steps.append({"step": f"гео группы US->{ISOLATED_COUNTRY} (без reload)", "expect": "bid", "seconds": None if secs is None else round(secs, 2),
                  "ok": secs is not None, "seen": seen if secs is None else None})
    # статус креатива: pending (подготовка напрямую в БД) -> approve через API модерации (без reload)
    f.exec("UPDATE creatives SET status = 'pending' WHERE id = $1", f.creative_id)
    steps.append(_step(f, "креатив pending (подготовка в БД)", "no-bid"))
    f.api.call("POST", f"/moderation/{f.creative_id}/approve")
    secs, seen = f.wait_for("bid", PROPAGATION_DEADLINE_S, reload=False)
    steps.append({"step": "approve креатива через API модерации (без reload)", "expect": "bid",
                  "seconds": None if secs is None else round(secs, 2), "ok": secs is not None,
                  "seen": seen if secs is None else None})
    # бюджет группы: резерв работает только при test=0 (искусственные деньги стенда), лимит приходит из фида
    try:
        f.patch_li(daily_budget=0.0001)
        secs, seen = f.wait_for("no-bid", PROPAGATION_DEADLINE_S, reload=False, test=0)
        steps.append({"step": "daily_budget группы 2000->0.0001, test=0 (без reload)", "expect": "no-bid",
                      "seconds": None if secs is None else round(secs, 2), "ok": secs is not None,
                      "seen": seen if secs is None else None})
        f.patch_li(daily_budget=2000)
        secs, seen = f.wait_for("bid", PROPAGATION_DEADLINE_S, reload=False, test=0)
        steps.append({"step": "daily_budget группы 0.0001->2000, test=0 (без reload)", "expect": "bid",
                      "seconds": None if secs is None else round(secs, 2), "ok": secs is not None,
                      "seen": seen if secs is None else None})
    finally:
        f.patch_li(daily_budget=2000)
    return [_verdict("TGT-13", steps, "изменения таргетинга группы, статуса креатива и суточного бюджета группы доходят до всех "
                                      f"реплик без reload за ≤ {PROPAGATION_DEADLINE_S:.0f} с (бюджет проверен на test=0)")]


def tgt14_ssp_exclusion(f):
    """Разрешённые и запрещённые SSP у кампании: ssp_allowlist группы (ручной, UI) и optimizer_blocks (автоматический)."""
    pa, pb = f.stand["partners"]["A"]["id"], f.stand["partners"]["B"]["id"]
    steps = [_step(f, "baseline A", "bid", partner="A"), _step(f, "baseline B", "bid", partner="B")]
    # 1) белый список: только A
    f.patch_li(targeting=f.targeting(ssp_allowlist=[pa]))
    steps.append(_step(f, "ssp_allowlist=[A]: A разрешён", "bid", partner="A"))
    steps.append(_step(f, "ssp_allowlist=[A]: B не в списке", "no-bid", partner="B"))
    f.patch_li(targeting=f.targeting(ssp_allowlist=[pb]))
    steps.append(_step(f, "ssp_allowlist=[B]: A не в списке", "no-bid", partner="A"))
    steps.append(_step(f, "ssp_allowlist=[B]: B разрешён", "bid", partner="B"))
    f.patch_li(targeting=f.targeting())
    steps.append(_step(f, "белый список снят: A", "bid", partner="A"))
    steps.append(_step(f, "белый список снят: B", "bid", partner="B"))
    # 2) запрет: блок кампании на партнёра A (так исключает оптимизатор; снимается через API кабинета)
    block_id = f.val(
        "INSERT INTO optimizer_blocks (campaign_id, block_type, block_value, reason, metrics) "
        "VALUES ($1, 'supply_partner', $2, 'cdsp-test TGT-14', '{}'::jsonb) RETURNING id", f.campaign_id, pa)
    try:
        steps.append(_step(f, "блок на A: A исключён", "no-bid", partner="A"))
        steps.append(_step(f, "блок на A: B продолжает получать ставки", "bid", partner="B"))
    finally:
        f.api.call("DELETE", f"/campaigns/{f.campaign_id}/blocks/{block_id}")
    steps.append(_step(f, "блок снят через API: A", "bid", partner="A"))
    res = _verdict("TGT-14", steps, "ssp_allowlist и блок кампании на партнёра исключают SSP ровно как задано (на всех репликах), "
                                    "соседний партнёр не затронут, после снятия ставки возвращаются")
    res.evidence["mechanisms"] = {"allow": "targeting.ssp_allowlist группы (список ID партнёров, редактируется в кабинете)",
                                  "deny": "optimizer_blocks(block_type=supply_partner): создаёт оптимизатор, снять можно через API кабинета"}
    return [res]


SCENARIOS = (tgt01_statuses, tgt02_dates, tgt12_pause_propagation, tgt13_feed_updates, tgt14_ssp_exclusion)


def guard(a):
    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        return "задайте CENTRALDSP_TEST_MODE=1 (подтверждение, что цель - изолированный стенд)"
    if os.environ.get("CDSP_STAND_TEST0") != "1":
        return "задайте CDSP_STAND_TEST0=1: проверка бюджета идёт на test=0 (резервы на искусственных деньгах стенда)"
    if not os.environ.get("RTB_API_TOKEN"):
        return "нужен RTB_API_TOKEN стенда (принудительный reload фида и подготовка шагов)"
    for u in [a.api_url, *a.bidder]:
        if (urlsplit(u).hostname or "") not in LOOPBACK:
            return f"адрес {u!r} не loopback: сценарий меняет кампании, только локальный стенд"
    u = urlsplit(a.dsn)
    if (u.hostname or "") not in LOOPBACK or "stand" not in u.path:
        return "--dsn должен быть loopback и с 'stand' в имени БД"
    if len(set(a.bidder)) < 2:
        return "нужно минимум две разные реплики bidder"
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api-url", required=True)
    p.add_argument("--bidder", action="append", default=[])
    p.add_argument("--dsn", required=True)
    p.add_argument("--admin-email", required=True)
    p.add_argument("--admin-password", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--only", action="append", choices=[s.__name__ for s in SCENARIOS])
    p.add_argument("--json-out")
    a = p.parse_args(argv)
    why = guard(a)
    if why:
        print(f"guard: {why}", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    api = Api(a.api_url)
    api.call("POST", "/auth/login", {"email": a.admin_email, "password": a.admin_password})
    stand = seed(api, f"{a.run_id}t", a.admin_email, a.admin_password)
    fleet = Fleet(api, [b.rstrip("/") for b in a.bidder], a.dsn, a.run_id, stand, os.environ["RTB_API_TOKEN"])
    fleet.patch_li(targeting=fleet.targeting())
    results = []
    try:
        secs, seen = fleet.wait_for("bid", 60, reload=True)
        if secs is None:
            results.append(Result("TGT-01", NOT_TESTED,
                                  f"кампания сценария (гео {ISOLATED_COUNTRY}) не получает ставок на репликах: {seen}. Частая причина: "
                                  "гео-предфильтр bidder (THROTTLE_COUNTRIES, по умолчанию ru,rus) отбрасывает запросы из "
                                  f"{ISOLATED_COUNTRY_A3}; на стенде переменная должна быть задана пустой, как в compose.yml"))
        else:
            for fn in SCENARIOS:
                if a.only and fn.__name__ not in a.only:
                    continue
                try:
                    results += fn(fleet)
                except Exception as e:  # noqa: BLE001 - сценарий упал = FAIL с причиной, прогон продолжается
                    results.append(Result(fn.__name__.split("_")[0].upper().replace("TGT", "TGT-"), FAIL,
                                          f"сценарий упал: {type(e).__name__}: {e}"))
                print(f"[{a.run_id}] {fn.__name__}: {results[-1].id}={results[-1].status}", flush=True)
    finally:
        fleet.close()
    for r in results:
        print(f"{r.status:11} {r.id:7} {r.detail[:300]}")
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "stand": STAND_NOTE, "verdict": overall(results), "replicas": len(a.bidder),
                                   "propagation_deadline_s": PROPAGATION_DEADLINE_S})
    return EXIT_CODES[overall(results)]


if __name__ == "__main__":
    sys.exit(main())
