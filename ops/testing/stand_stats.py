#!/usr/bin/env python3
"""Раздел I на изолированном compose-стенде: STA-02, STA-05, STA-08.

  STA-02  перезапуск consumer (backend: graceful restart и SIGKILL посреди потока ставок):
          каждая ставка ровно один раз в bid_events, stats_hourly.bids +N.
  STA-05  остановка PostgreSQL на ~25 с под нагрузкой, затем восстановление БЕЗ перезапуска backend:
          backlog лежит в Redis, после восстановления обработан полностью.
  STA-08  закупка (SSP-sim) / ledger / net в stats_hourly / клиентский расход (гость с наценкой 30 %
          через API) / доход сверяются раздельно.

Рвёт сервисы стенда, поэтому только на проекте COMPOSE_PROJECT_NAME=centraldsp-ci-stand-* и только
loopback. Запускать ПОСЛЕДНИМ среди проверок стенда (после него backend/postgres подняты заново).

Кампанию засева не использует (F-24): после E2E у неё нет активных креативов. Выводит её из торгов и
засевает на каждый запуск свою (own_stand), поэтому результат не зависит от порядка шагов и снимка фида.

    CENTRALDSP_TEST_MODE=1 CDSP_STAND_TEST0=1 python ops/testing/stand_stats.py --stand-file ... --dsn ... \\
        --redis ... --bidder ... --backend http://127.0.0.1:18000 --admin-email ... --admin-password ... \\
        --run-id ... --json-out stats.json
Exit: как run_suite.py (0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED).
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from sta_judges import judge_outage, judge_restart, judge_three_way  # noqa: E402
from stand_events import CLEAR_COST, STAND_NOTE, Stand, ev, guard, http  # noqa: E402
from seed_stand import Api, PW, seed  # noqa: E402

import asyncpg  # noqa: E402

STREAM, GROUP = "rtb:events", "backend"
MARKUP_PCT = 30


def dc(*args, timeout=300):
    subprocess.run(["docker", "compose", *args], check=True, timeout=timeout)


def group_state(r):
    for g in r.xinfo_groups(STREAM):
        name = g.get("name")
        if (name.decode() if isinstance(name, bytes) else name) == GROUP:
            return int(g.get("pending") or 0), (None if g.get("lag") is None else int(g["lag"]))
    return 0, None


def wait_idle(r, timeout=180):
    """Группа без pending и lag два опроса подряд. True, если дождались."""
    t0, ok = time.time(), 0
    while time.time() - t0 < timeout:
        pending, lag = group_state(r)
        ok = ok + 1 if pending == 0 and lag in (0, None) else 0
        if ok >= 2:
            return True
        time.sleep(2)
    return False


class Sender:
    """Поток ставок test=0 партнёром A с двух реплик bidder; failures считаем, не роняем."""

    def __init__(self, st, total, workers=8, pause=0.05):
        self.st, self.total, self.pause = st, total, pause
        self.ids, self.failures, self.lock = [], 0, threading.Lock()
        self.errors = Counter()
        self.left = total
        self.threads = [threading.Thread(target=self._run, args=(i,)) for i in range(workers)]

    def _run(self, w):
        while True:
            with self.lock:
                if self.left <= 0:
                    return
                self.left -= 1
            try:
                b = self.st.bid("A", test=0, bidder=w % len(self.st.a.bidder))
                with self.lock:
                    self.ids.append(b["id"])
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self.failures += 1
                    self.errors[str(e)[:90]] += 1
            time.sleep(self.pause)

    def start(self):
        for t in self.threads:
            t.start()

    def sent(self):
        with self.lock:
            return len(self.ids)

    def join(self):
        for t in self.threads:
            t.join()


class Monitor:
    """Максимум непрочитанного и неподтверждённого (lag + pending) за время действия."""

    def __init__(self, r):
        self.r, self.peak, self.stop = r, 0, threading.Event()
        self.t = threading.Thread(target=self._run)

    def _run(self):
        while not self.stop.is_set():
            try:
                pending, lag = group_state(self.r)
                self.peak = max(self.peak, pending + (lag or 0))
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.t.join()


def rows_by_id(st, ids):
    rows = st.q("SELECT bid_id, count(*) AS n FROM bid_events WHERE event_type = 'bid' AND bid_id = ANY($1::text[]) "
                "GROUP BY 1", list(set(ids)))
    return {r["bid_id"]: int(r["n"]) for r in rows}


def stats_bids(st):
    return int(st.val("SELECT coalesce(sum(bids),0) FROM stats_hourly WHERE campaign_id = $1", st.campaign_id))


def reconnect_db(st, dsn, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st.db = st.loop.run_until_complete(asyncpg.connect(dsn, timeout=5))
            return True
        except Exception:  # noqa: BLE001
            time.sleep(2)
    return False


def sta02(st):
    out, detail = [], {}
    for mode in ("restart", "kill"):
        if not wait_idle(st.r):
            return [Result("STA-02", NOT_TESTED, "очередь не опустела до начала сценария")]
        b0 = stats_bids(st)
        sender = Sender(st, total=260)
        with Monitor(st.r) as mon:
            sender.start()
            while sender.sent() < 60 and any(t.is_alive() for t in sender.threads):
                time.sleep(0.2)
            if sender.sent() < 60:
                sender.join()
                return [Result("STA-02", FAIL, f"{STAND_NOTE}: поток ставок не пошёл: принято {sender.sent()} из 260, "
                                               f"ошибки {dict(sender.errors.most_common(3))}")]
            if mode == "restart":
                dc("restart", "backend")
            else:
                dc("kill", "-s", "SIGKILL", "backend")
                time.sleep(3)
                dc("up", "-d", "--wait", "--wait-timeout", "180", "backend")
            sender.join()
            drained = wait_idle(st.r)
        backlog = mon.peak
        rows = rows_by_id(st, sender.ids)
        verdict, why = judge_restart(sent_ids=sender.ids, rows_by_id=rows, stats_bids_delta=stats_bids(st) - b0,
                                     backlog_seen=backlog)
        detail[mode] = ev(sent=len(sender.ids), send_failures=sender.failures, drained=drained,
                          rows_total=sum(rows.values()), distinct_in_db=len(rows), stats_bids_delta=stats_bids(st) - b0,
                          peak_backlog=backlog, why=why)
        out.append((mode, verdict, why, drained))
    verdicts = [v for _, v, _, _ in out]
    if False in verdicts or not all(d for *_, d in out):
        status = FAIL
    elif None in verdicts:
        status = NOT_TESTED
    else:
        status = PASS
    text = "; ".join(f"{m}: {w}" for m, _, w, _ in out)
    return [Result("STA-02", status,
                   f"{STAND_NOTE}: graceful restart и SIGKILL backend под потоком ставок ({detail['restart']['sent']} и "
                   f"{detail['kill']['sent']}): {text}. Контейнер тот же -> дочитан свой pending (claim чужого pending: STA-04, "
                   f"не проверялся)", detail)]


def nobid_counts(bidders):
    import re
    import urllib.request
    out = {}
    for i, b in enumerate(bidders):
        text = urllib.request.urlopen(b.rstrip("/") + "/metrics", timeout=5).read().decode()
        for m in re.finditer(r'^bidder_no_bid_total\{reason="([^"]+)"\} (\d+)', text, re.M):
            out[f"{i}:{m.group(1)}"] = int(m.group(2))
    return out


def backend_counter(a, name):
    import re
    import urllib.request
    text = urllib.request.urlopen(a.backend[0].rstrip("/") + "/metrics", timeout=5).read().decode()
    return sum(int(float(m.group(1))) for m in re.finditer(rf"^{name}(?:\{{[^}}]*\}})? ([0-9.e+]+)$", text, re.M))


DEAD_STREAM = "rtb:events:dead"


def sta05(st, dsn, hold=25, a=None):
    # Контроль: до остановки БД bidder торгует (ставка 200); её событие дренируется до базовой точки.
    t0, ready = time.time(), False
    while time.time() - t0 < 60 and not ready:
        try:
            st.bid("A", test=0)
            ready = True
        except Exception:  # noqa: BLE001
            time.sleep(10)
    if not ready:
        return [Result("STA-05", NOT_TESTED, f"до остановки БД bidder не отвечал ставкой 200 за 60 с; no-bid по метрикам: {nobid_counts(st.a.bidder)}")]
    if not wait_idle(st.r):
        return [Result("STA-05", NOT_TESTED, "очередь не опустела до начала сценария")]
    b0, x0 = stats_bids(st), int(st.r.xlen(STREAM))
    dead0 = int(st.r.xlen(DEAD_STREAM))
    unavail0 = backend_counter(a, "rtb_events_db_unavailable_total") if a else None
    dc("stop", "postgres")
    down_at = time.time()
    down = False
    async def probe():
        await (await asyncpg.connect(dsn, timeout=3)).close()

    try:
        asyncio.run(probe())
    except Exception:  # noqa: BLE001
        down = True
    nb0 = nobid_counts(st.a.bidder)
    sender = Sender(st, total=60)
    sender.start()
    sender.join()
    nobid = {k: v - nb0.get(k, 0) for k, v in nobid_counts(st.a.bidder).items() if v - nb0.get(k, 0)}
    if not sender.ids:
        dc("start", "postgres")
        reconnect_db(st, dsn)
        return [Result("STA-05", NOT_TESTED, f"{STAND_NOTE}: при остановленной БД bidder не принял ни одной ставки из "
                       f"{sender.failures}: {dict(sender.errors)}; причины no-bid по метрикам bidder: {nobid}",
                       ev(send_errors=dict(sender.errors), db_was_down=down, nobid_reasons=nobid))]
    time.sleep(hold)
    pending, lag = group_state(st.r)
    growth = int(st.r.xlen(STREAM)) - x0
    dc("start", "postgres")
    db_down_seconds = round(time.time() - down_at, 1)
    if not reconnect_db(st, dsn):
        return [Result("STA-05", FAIL, "PostgreSQL не поднялся за 90 с после start")]
    drained = wait_idle(st.r, timeout=240)
    rows = rows_by_id(st, sender.ids)
    delta = stats_bids(st) - b0
    verdict, why = judge_outage(sent_ids=sender.ids, rows_by_id=rows, stats_bids_delta=delta, db_was_down=down,
                                xlen_growth=growth)
    dead_delta = int(st.r.xlen(DEAD_STREAM)) - dead0
    unavail_delta = backend_counter(a, "rtb_events_db_unavailable_total") - unavail0 if a else None
    dups = sum(1 for n in rows.values() if n > 1)
    if verdict and dead_delta:
        verdict, why = False, f"{dead_delta} событий ушло в {DEAD_STREAM} из-за простоя БД"
    status = NOT_TESTED if verdict is None else (PASS if verdict and drained else FAIL)
    if verdict and not drained:
        why = "очередь не опустела за 240 с после восстановления БД (backend без перезапуска)"
    return [Result("STA-05", status,
                   f"{STAND_NOTE}: PostgreSQL остановлен на {db_down_seconds} с под потоком ставок; отправлено {len(sender.ids)}, "
                   f"в БД {len(rows)} (строк {sum(rows.values())}, дублей {dups}), в {DEAD_STREAM} +{dead_delta}, "
                   f"rtb_events_db_unavailable_total +{unavail_delta}; в Redis backlog "
                   f"xlen +{growth}, pending {pending}, lag {lag}; после start без перезапуска backend: {why}",
                   ev(sent=len(sender.ids), send_failures=sender.failures, send_errors=dict(sender.errors), db_was_down=down, xlen_growth=growth,
                      pending_during=pending, lag_during=lag, drained=drained, distinct_in_db=len(rows),
                      rows_total=sum(rows.values()), stats_bids_delta=delta, duplicates=dups,
                      dead_stream_delta=dead_delta, db_unavailable_total_delta=unavail_delta,
                      db_down_seconds=db_down_seconds))]


def summary_spend(api, campaign_id):
    return Decimal(str(api.call("GET", f"/stats/summary?hours=24&campaign_id={campaign_id}")["spend"]))


def sta08(st, a):
    admin = Api(a.backend[0])
    admin.call("POST", "/auth/login", {"email": a.admin_email, "password": a.admin_password})
    email = f"stand-guest-{st.run_id}@stand.centraldsp.dev"
    g = admin.call("POST", "/share/guests", {"email": email, "password": PW, "name": f"guest {st.run_id}",
                                              "advertiser_id": str(st.advertiser_id), "markup_extra_pct": MARKUP_PCT})
    snapshot = Decimal(str(g.get("markup_mult_snapshot")))
    guest = Api(a.backend[0])
    guest.call("POST", "/auth/login", {"email": email, "password": PW})
    wait = time.time()
    prices = [Decimal(p) for p in ("10", "20", "25", "30", "40")] * 3
    net0, led0, adm0, cli0, bal0 = (Decimal(st.stats_sum()["s"]), st.ledger_spend_total(),
                                    summary_spend(admin, st.campaign_id), summary_spend(guest, st.campaign_id), st.balance())
    for p in prices:
        b = st.bid("A")
        st.cb(b["_urls"]["nurl"], price=p)
        st.cb(b["_urls"]["burl"], price=p)
    purchase_sim = sum(p / 1000 for p in prices)
    while time.time() - wait < 45 and Decimal(st.stats_sum()["s"]) - net0 < purchase_sim:
        time.sleep(2)
    net = Decimal(st.stats_sum()["s"]) - net0
    ledger = st.ledger_spend_total() - led0
    admin_api = summary_spend(admin, st.campaign_id) - adm0
    client_api = summary_spend(guest, st.campaign_id) - cli0
    balance = bal0 - st.balance()
    ok, issues = judge_three_way(purchase_sim=purchase_sim, ledger=ledger, net_stats=net, admin_api=admin_api,
                                 client_api=client_api, mult=Decimal("1") + Decimal(MARKUP_PCT) / 100)
    if snapshot != Decimal("1.3"):
        ok, issues = False, issues + [f"snapshot наценки гостя {snapshot} != 1.3"]
    income = client_api - purchase_sim
    return [Result("STA-08", PASS if ok else FAIL,
                   f"{STAND_NOTE}: {len(prices)} показов (burl): закупка SSP-sim {purchase_sim}, ledger {ledger}, "
                   f"net stats_hourly {net}, admin API {admin_api}, клиент (гость, +{MARKUP_PCT}%) {client_api}, "
                   f"доход {income}; списано с баланса рекламодателя {balance}"
                   + ("" if ok else f"; расхождения: {issues}"),
                   ev(purchase_sim=purchase_sim, ledger=ledger, net_stats=net, admin_api=admin_api,
                      client_api=client_api, income=income, advertiser_balance_delta=balance, snapshot=snapshot,
                      issues=issues))]


def reload_feeds(a) -> None:
    for base in a.bidder:
        code, body, _ = http("POST", f"{base}/internal/feed/reload",
                             headers={"X-CentralDSP-Internal-Check": os.environ["RTB_API_TOKEN"]})
        if code != 200:
            raise RuntimeError(f"feed reload на {base}: HTTP {code} {body[:120]!r}")


def gets_bid(st) -> bool:
    try:
        st.bid("A", test=1)
        return True
    except RuntimeError:
        return False


def archive_creatives(api, campaign_id) -> None:
    for c in api.call("GET", f"/creatives?campaign_id={campaign_id}"):
        if c["status"] != "archived":
            api.call("PATCH", f"/creatives/{c['id']}", {"status": "archived"})


def retire_shared_campaign(st, api, a) -> Result:
    """F-24, негативный контроль: кампания засева выводится из торгов так же, как в E2E (архив креативов),
    и фид перечитывается сразу, чтобы STA не могли держаться на старом снимке. Дальше она обязана давать 204."""
    archive_creatives(api, st.campaign_id)
    reload_feeds(a)
    silent = not gets_bid(st) and not gets_bid(st)
    return Result("F-24", PASS if silent else FAIL,
                  f"{STAND_NOTE}: кампания засева без активных креативов после reload фида: "
                  + ("204" if silent else "всё ещё получает ставку, контроль недействителен"))


def own_stand(a) -> dict:
    """F-24: свой рекламодатель, кампания, креатив и партнёры на этот запуск (тот же seed(), что у засева).
    Токены партнёров остаются только в памяти процесса."""
    return seed(Api(a.backend[0]), f"{a.run_id}o{int(time.time())}", a.admin_email, a.admin_password)


def ready(st, timeout=35) -> bool:
    deadline = time.time() + timeout
    while not gets_bid(st):
        if time.time() > deadline:
            return False
        time.sleep(2)
    return True


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stand-file", required=True)
    p.add_argument("--dsn", required=True)
    p.add_argument("--redis", required=True)
    p.add_argument("--bidder", action="append", required=True)
    p.add_argument("--backend", action="append", required=True)
    p.add_argument("--admin-email", required=True)
    p.add_argument("--admin-password", required=True)
    p.add_argument("--run-id", default="s" + time.strftime("%H%M%S"))
    p.add_argument("--json-out")
    p.add_argument("--only", action="append", choices=["sta02", "sta05", "sta08"])
    a = p.parse_args(argv)
    a.proxy, a.proxy_host = "http://127.0.0.1:1", "x"
    if (why := guard(a)):
        print(f"guard: {why}", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    if not os.environ.get("COMPOSE_PROJECT_NAME", "").startswith("centraldsp-ci-stand-"):
        print("guard: COMPOSE_PROJECT_NAME должен начинаться с centraldsp-ci-stand-", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    want = lambda n: not a.only or n in a.only  # noqa: E731
    st = Stand(a, json.loads(Path(a.stand_file).read_text()))
    results = []
    own = None
    try:
        admin = Api(a.backend[0])
        admin.call("POST", "/auth/login", {"email": a.admin_email, "password": a.admin_password})
        results.append(retire_shared_campaign(st, admin, a))
        st.close()
        own = own_stand(a)
        st = Stand(a, own)
        reload_feeds(a)
        if not ready(st):
            raise SystemExit("своя кампания STA не получает ставку за 35 с после reload")
        for name, fn in (("sta08", lambda: sta08(st, a)), ("sta05", lambda: sta05(st, a.dsn, a=a)),
                         ("sta02", lambda: sta02(st))):
            if not want(name):
                continue
            try:
                results += fn()
            except Exception as e:  # noqa: BLE001
                results.append(Result(name.upper().replace("STA", "STA-"), FAIL, f"сценарий упал: {type(e).__name__}: {e}"))
            print(f"[{a.run_id}] {name}: {results[-1].status}")
    finally:
        try:
            dc("up", "-d", "--wait", "--wait-timeout", "180", "postgres", "backend")
        except Exception as e:  # noqa: BLE001
            print(f"restore: {e}", file=sys.stderr)
        try:
            st.close()
        except Exception:  # noqa: BLE001
            pass
        if own:
            # Своя кампания не должна остаться в торгах: иначе она выигрывает ставки следующих шагов стенда.
            try:
                admin = Api(a.backend[0])
                admin.call("POST", "/auth/login", {"email": a.admin_email, "password": a.admin_password})
                archive_creatives(admin, own["campaign_id"])
                reload_feeds(a)
            except (Exception, SystemExit) as e:  # noqa: BLE001 - Api.call бросает SystemExit
                results.append(Result("F-24", FAIL, f"{STAND_NOTE}: своя кампания STA не выведена из торгов: {e}"))
    verdict = overall(results)
    for r in results:
        print(f"{r.status:11} {r.id:7} {r.detail}")
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "stand": STAND_NOTE, "verdict": verdict})
    print(f"verdict: {verdict}")
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
