#!/usr/bin/env python3
"""Разделы H (callback-события) и G (деньги) на ИЗОЛИРОВАННОМ стенде с test=0.

В отличие от run_suite.py (всегда test=1, годится для любого стенда), этот прогон
двигает деньги: ставки test=0 резервируют бюджет, win/burl списывают по ledger.
Поэтому он работает только на локальном изолированном стенде:

  - все адреса (bidder, backend, proxy, Postgres, Redis) только loopback;
  - имя БД содержит "stand";
  - CENTRALDSP_TEST_MODE=1 и CDSP_STAND_TEST0=1;
  - деньги искусственные (засев seed_stand.py), все request id несут run_id.

    CENTRALDSP_TEST_MODE=1 CDSP_STAND_TEST0=1 python ops/testing/stand_events.py \\
        --stand-file /tmp/cdsp-stand2.json --dsn postgresql://dsp:dsp@127.0.0.1:5432/dsp_stand2 \\
        --redis redis://127.0.0.1:6379/6 \\
        --bidder http://127.0.0.1:18090 --bidder http://127.0.0.1:18091 \\
        --backend http://127.0.0.1:18000 --backend http://127.0.0.1:18001 \\
        --proxy http://127.0.0.1:18080 --proxy-host 127.0.0.1:18080 \\
        --run-id h2 --json-out /tmp/report-h2.json

--proxy-host — адрес сайта в Caddyfile стенда (DOMAIN). На чужой Host Caddy отвечает
пустым 200, поэтому EVT-01 проверяет и Content-Type, а не только код.

EVENT_TOKEN_SECRET из окружения нужен только EVT-03 (подписанный токен неизвестного
и просроченного бида); без него эти проверки дают NOT TESTED. Секрет не печатается.

Зависимости: asyncpg и redis (есть в venv backend).
Exit: как run_suite.py (0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED).
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from money_judges import (judge_late_win, judge_loss_control, judge_loss_release, judge_race,  # noqa: E402
                          judge_ttl_release)
from simclient import TOKEN_HEADER, make_bid_request  # noqa: E402

import asyncpg  # noqa: E402
import redis  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
CLEAR_CPM = Decimal("30")          # подставляемая цена клиринга, RUB CPM
CLEAR_COST = Decimal("0.03")       # ожидаемое списание за показ: 30 / 1000
STAND_NOTE = "локальный стенд"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(method, url, body=None, headers=None, timeout=10.0):
    """(status, body, headers) без следования редиректам; status 0 = сеть.
    headers — email.message.Message: get() без учёта регистра (uvicorn шлёт `location`)."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b"", {}


def same_money(a, b, eps=Decimal("0.000001")):
    """avail/res в Redis — float (INCRBYFLOAT), ledger — numeric(14,6): сравниваем с точностью ledger."""
    return abs(Decimal(a) - Decimal(b)) < eps


class Stand:
    def __init__(self, a, stand):
        self.a = a
        self.stand = stand
        self.run_id = a.run_id
        self.loop = asyncio.new_event_loop()
        self.db = self.loop.run_until_complete(asyncpg.connect(a.dsn))
        self.r = redis.Redis.from_url(a.redis, decode_responses=True)
        self.campaign_id = stand["campaign_id"]
        self.advertiser_id = self.val("SELECT advertiser_id FROM campaigns WHERE id = $1", self.campaign_id)
        self._rr = 0

    # --- БД / Redis --------------------------------------------------------
    def q(self, sql, *args):
        return self.loop.run_until_complete(self.db.fetch(sql, *args))

    def val(self, sql, *args):
        return self.loop.run_until_complete(self.db.fetchval(sql, *args))

    def spend(self, bid_id):
        row = self.q("SELECT count(*) AS n, coalesce(sum(abs(amount)), 0) AS s FROM transactions "
                     "WHERE bid_id = $1 AND type = 'spend'", bid_id)[0]
        return int(row["n"]), Decimal(row["s"])

    def events(self, bid_id):
        return Counter({r["event_type"]: r["n"] for r in self.q(
            "SELECT event_type, count(*) AS n FROM bid_events WHERE bid_id = $1 GROUP BY 1", bid_id)})

    def ledger_spend_total(self):
        return Decimal(self.val("SELECT coalesce(sum(abs(amount)), 0) FROM transactions "
                                "WHERE advertiser_id = $1 AND type = 'spend'", self.advertiser_id))

    def balance(self):
        return Decimal(self.val("SELECT balance FROM advertisers WHERE id = $1", self.advertiser_id))

    def reserved(self):
        return Decimal(self.r.get(f"res:camp:{self.campaign_id}") or "0")

    def avail(self):
        return Decimal(self.r.get(f"avail:camp:{self.campaign_id}") or "0")

    def pending(self, bid_id):
        return self.r.zscore("pending:bids", bid_id) is not None

    def reserve_expired_total(self):
        """Сумма bidder_reserve_expired_total по репликам bidder; None, если /metrics недоступен."""
        total = 0
        for base in self.a.bidder:
            code, body, _ = http("GET", f"{base}/metrics")
            m = re.search(rb"^bidder_reserve_expired_total(?:\{[^}]*\})?\s+([0-9.eE+-]+)", body, re.M)
            if code != 200 or not m:
                return None
            total += int(float(m.group(1)))
        return total

    def stats_sum(self):
        row = self.q("SELECT coalesce(sum(wins),0) w, coalesce(sum(impressions),0) i, coalesce(sum(clicks),0) c, "
                     "coalesce(sum(spend),0) s FROM stats_hourly WHERE campaign_id = $1", self.campaign_id)[0]
        return dict(row)

    # --- торги и callback'и ------------------------------------------------
    def bid(self, partner="A", test=0, bidder=None):
        p = self.stand["partners"][partner]
        if bidder is None:
            bidder = self._rr % len(self.a.bidder)
            self._rr += 1
        req = make_bid_request(self.run_id)
        req["test"] = test
        s, body, _ = http("POST", f"{self.a.bidder[bidder]}/rtb/bid/{p['endpoint_key']}", json.dumps(req).encode(),
                          {"Content-Type": "application/json", TOKEN_HEADER: p["token"]})
        if s != 200:
            raise RuntimeError(f"ставка партнёра {partner} через bidder#{bidder}: HTTP {s} {body[:120]!r}")
        b = json.loads(body)["seatbid"][0]["bid"][0]
        urls = {"nurl": b["nurl"], "burl": b.get("burl"), "lurl": b.get("lurl")}
        for kind in ("imp", "click", "view"):
            m = re.search(r"https?://[^\"'\s<>]*/api/rtb/" + kind + r"\?bid=[^\"'\s<>&]+", b.get("adm") or "")
            urls[kind] = m.group(0) if m else None
        b["_urls"] = urls
        b["_token"] = parse_qs(urlsplit(b["nurl"]).query)["bid"][0]
        return b

    def target(self, url, via, price=None, loss=None):
        """URL из ответа -> (адрес, заголовки) на конкретную реплику backend/bidder или прокси."""
        if price is not None:
            url = url.replace("${AUCTION_PRICE}", str(price))
        if loss is not None:
            url = url.replace("${AUCTION_LOSS}", str(loss)).replace("${AUCTION_MIN_TO_WIN}", "0")
        parts = urlsplit(url)
        path_q = parts.path + ("?" + parts.query if parts.query else "")
        if via == "proxy":
            return self.a.proxy + path_q, {"Host": self.a.proxy_host}
        kind, idx = via
        if kind == "backend":
            return self.a.backend[idx] + path_q.removeprefix("/api"), {}
        return self.a.bidder[idx] + path_q, {}

    def cb(self, url, via=("backend", 0), price=None, loss=None):
        u, h = self.target(url, via, price, loss)
        return http("GET", u, headers=h)

    def close(self):
        self.loop.run_until_complete(self.db.close())
        self.loop.close()


def ev(**kw):
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in kw.items()}


def backends(st):
    return [("backend", i) for i in range(len(st.a.backend))]


# --- H. Callback-события --------------------------------------------------------

def evt01(st):
    """Все ссылки реального ответа через прокси (Caddy) по HTTP с Host стенда."""
    b = st.bid("A")
    u = b["_urls"]
    got, kinds = {}, {}

    def call(name, url, **kw):
        # Код 200 сам по себе не доказательство: Caddy на чужой Host отвечает пустым 200.
        s, body, h = st.cb(url, "proxy", **kw)
        got[name] = s
        kinds[name] = (h.get("Content-Type") or "").split(";")[0] or ("empty" if not body else "?")
        return h

    call("win", u["nurl"], price=CLEAR_CPM)
    call("burl", u["burl"], price=CLEAR_CPM)
    for k in ("imp", "view"):
        if u[k]:
            call(k, u[k])
    loc = call("click", u["click"]).get("Location", "") if u["click"] else ""
    b2 = st.bid("A")
    call("loss", b2["_urls"]["lurl"], loss=102)
    want = {"win": (200, "application/json"), "burl": (200, "application/json"), "imp": (200, "image/gif"),
            "view": (200, "image/gif"), "click": (302, None), "loss": (204, None)}
    bad = {k: (got.get(k), kinds.get(k)) for k, (code, ctype) in want.items()
           if got.get(k) != code or (ctype and kinds.get(k) != ctype)}
    clid_ok = f"cdsp_clid={b['id']}" in loc and loc.startswith("https://example.com/landing")
    n, s_ = st.spend(b["id"])
    ok = not bad and clid_ok and n == 1 and s_ == CLEAR_COST
    return [Result("EVT-01", PASS if ok else FAIL,
                   f"{STAND_NOTE}: через Caddy (HTTP, Host={st.a.proxy_host}); публичный HTTPS не проверялся. "
                   + ("все ссылки ответили ожидаемо" if ok else f"расхождения: {bad}, click->{loc[:80]!r}, spend={n}/{s_}"),
                   ev(codes=got, content_types=kinds, click_location=loc[:120], spend_n=n, spend=s_))]


def _tamper_sig(tok):
    v, bid_id, exp, sig = tok.split(".")
    return f"{v}.{bid_id}.{exp}.{sig[:-1]}{'0' if sig[-1] != '0' else '1'}"


def _swap_bid(tok):
    v, _bid_id, exp, sig = tok.split(".")
    return f"{v}.{uuid.uuid4()}.{exp}.{sig}"


def evt02(st):
    """Подделанная подпись и чужой bid ID: отказ, событий и денег нет; настоящий токен после этого работает."""
    b = st.bid("A")
    tok = b["_token"]
    swapped = _swap_bid(tok)
    swapped_id = swapped.split(".")[1]
    codes = {}
    for label, bad in (("sig", _tamper_sig(tok)), ("bid_id", swapped)):
        for kind in ("nurl", "burl", "click", "imp", "view"):
            url = b["_urls"][kind]
            if not url:
                continue
            url = url.replace(tok, bad)
            codes[f"{label}:{kind}"] = st.cb(url, ("backend", len(codes) % len(st.a.backend)), price=CLEAR_CPM)[0]
    events_real, events_fake = st.events(b["id"]), st.events(swapped_id)
    spend_before = st.spend(b["id"])
    reject_ok = all(codes[k] == 403 for k in codes if k.split(":")[1] in ("nurl", "burl", "click"))
    pixel_ok = all(codes[k] == 200 for k in codes if k.split(":")[1] in ("imp", "view"))
    no_side = set(events_real) <= {"bid"} and not events_fake and spend_before == (0, 0)
    st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
    st.cb(b["_urls"]["burl"], price=CLEAR_CPM)
    after = st.spend(b["id"])
    ok = reject_ok and pixel_ok and no_side and after == (1, CLEAR_COST)
    return [Result("EVT-02", PASS if ok else FAIL,
                   f"{STAND_NOTE}: win/burl/click -> 403, imp/view -> пиксель без записи; событий по подделке нет; "
                   f"настоящий токен затем списал один раз" if ok else
                   f"коды {codes}, события real={dict(events_real)} fake={dict(events_fake)}, spend до={spend_before} после={after}",
                   ev(codes=codes, spend_after=list(map(str, after))))]


def _sign(secret, bid_id, exp):
    sig = hmac.new(secret.encode(), f"v1|{bid_id}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"v1.{bid_id}.{exp}.{sig}"


def evt03(st):
    """Неизвестный бид с верной подписью -> 404/пиксель, ничего не записано; просроченный токен -> 403."""
    secret = os.environ.get("EVENT_TOKEN_SECRET")
    if not secret:
        return [Result("EVT-03", NOT_TESTED, "нет EVENT_TOKEN_SECRET в окружении прогона: подписать токен нечем")]
    b = st.bid("A")
    base = b["_urls"]
    unknown_id = f"{st.run_id}-unknown-{uuid.uuid4().hex[:8]}"
    unk = _sign(secret, unknown_id, int(time.time()) + 3600)
    expired = _sign(secret, b["id"], int(time.time()) - 5)
    codes = {}
    for label, t in (("unknown", unk), ("expired", expired)):
        for kind in ("nurl", "burl", "click", "imp", "view"):
            if base[kind]:
                codes[f"{label}:{kind}"] = st.cb(base[kind].replace(b["_token"], t), price=CLEAR_CPM)[0]
    want = {"unknown:nurl": 404, "unknown:burl": 404, "unknown:click": 200, "unknown:imp": 200, "unknown:view": 200,
            "expired:nurl": 403, "expired:burl": 403, "expired:click": 403, "expired:imp": 200, "expired:view": 200}
    bad = {k: v for k, v in codes.items() if want.get(k) != v}
    side = {"unknown_events": dict(st.events(unknown_id)), "unknown_spend": st.spend(unknown_id)[0],
            "real_events": dict(st.events(b["id"])), "real_spend": st.spend(b["id"])[0]}
    no_side = not side["unknown_events"] and side["unknown_spend"] == 0 and set(side["real_events"]) <= {"bid"} \
        and side["real_spend"] == 0
    ok = not bad and no_side
    return [Result("EVT-03", PASS if ok else FAIL,
                   f"{STAND_NOTE}: неизвестный -> 404 (win/burl) / пиксель без записи; просроченный -> 403; записей нет"
                   if ok else f"неожиданные коды {bad}; побочные эффекты {side}", ev(codes=codes, **side))]


def evt04_mon03(st):
    """10 повторов каждого события, вперемешку по репликам backend: счётчики и списание по одному."""
    b = st.bid("A")
    u = b["_urls"]
    bal0 = st.balance()
    for i in range(10):
        via = backends(st)[i % len(st.a.backend)]
        for kind in ("nurl", "burl", "imp", "click", "view"):
            if u[kind]:
                st.cb(u[kind], via, price=CLEAR_CPM)
    e = st.events(b["id"])
    n, s = st.spend(b["id"])
    delta = bal0 - st.balance()
    want = {"win": 1, "billable": 1, "impression": 1, "click": 1, "viewable": 1}
    ok = all(e.get(k) == v for k, v in want.items()) and (n, s) == (1, CLEAR_COST) and delta == CLEAR_COST
    detail = (f"{STAND_NOTE}: 10×(win,burl,imp,click,view) на {len(st.a.backend)} репликах -> по 1 событию, "
              f"одно списание {s}" if ok else f"события {dict(e)}, spend {n}/{s}, баланс -{delta}")
    evidence = ev(events=dict(e), spend_n=n, spend=s, balance_delta=delta)
    return [Result("EVT-04", PASS if ok else FAIL, detail, evidence),
            Result("MON-03", PASS if ok else FAIL, detail, evidence)]


def evt05(st):
    """Порядок событий: burl до win; клик до показа; события после паузы кампании. Фиксируем модель."""
    obs = {}
    b = st.bid("A")
    st.cb(b["_urls"]["burl"], price=CLEAR_CPM)
    st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
    obs["burl_then_win"] = {"spend": list(map(str, st.spend(b["id"]))), "events": dict(st.events(b["id"]))}
    b = st.bid("A")
    st.cb(b["_urls"]["click"])
    st.cb(b["_urls"]["imp"])
    obs["click_then_imp"] = dict(st.events(b["id"]))
    b = st.bid("A")
    st.q("UPDATE campaigns SET status = 'paused' WHERE id = $1", st.campaign_id)
    try:
        st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
        st.cb(b["_urls"]["burl"], price=CLEAR_CPM)
        st.cb(b["_urls"]["imp"])
        obs["after_pause"] = {"spend": list(map(str, st.spend(b["id"]))), "events": dict(st.events(b["id"]))}
    finally:
        st.q("UPDATE campaigns SET status = 'active' WHERE id = $1", st.campaign_id)
    n_bw, s_bw = obs["burl_then_win"]["spend"]
    consistent = (n_bw == "1" and Decimal(s_bw) == CLEAR_COST
                  and obs["burl_then_win"]["events"].get("win") == 1
                  and obs["click_then_imp"].get("click") == 1 and obs["click_then_imp"].get("impression") == 1)
    detail = (f"{STAND_NOTE}: burl->win: одно списание, win засчитан (runbook rtb_alerts.md §burl_without_nurl "
              f"описывает этот случай); клик до показа: оба засчитаны; после паузы: "
              f"spend={obs['after_pause']['spend']}. Для «клик до показа» и «события после паузы» модели в "
              f"документации нет — PASS невозможен до её появления")
    if not consistent:
        return [Result("EVT-05", FAIL, "двойной учёт или потеря при обратном порядке: " + json.dumps(obs), obs)]
    return [Result("EVT-05", NOT_TESTED, detail, obs)]


def _pixel(st):
    owner = st.val("SELECT user_id FROM campaigns WHERE id = $1", st.campaign_id)
    pid = st.val("INSERT INTO pixels (user_id, name, domain) VALUES ($1, $2, 'example.com') RETURNING id",
                 owner, f"cdsp-test {st.run_id} pixel")
    gid = st.val("INSERT INTO goals (pixel_id, name, goal_type, match_value, value) "
                 "VALUES ($1, $2, 'event', 'purchase', 100) RETURNING id", pid, f"cdsp-test {st.run_id} goal")
    return str(pid), str(gid)


def _collect(st, pid, sid, clid):
    body = json.dumps({"pid": pid, "sid": sid, "type": "event", "name": "purchase", "clid": clid,
                       "url": "https://example.com/thanks", "ua": "Mozilla/5.0 (cdsp-test)"}).encode()
    return http("POST", f"{st.a.backend[0]}/pixel/collect", body, {"Content-Type": "application/json"})[0]


def evt06_07(st):
    """Конверсия по cdsp_clid из клика привязывается к своему биду; повтор дедуплицируется;
    неизвестный clid атрибуцию не создаёт."""
    pid, gid = _pixel(st)
    b = st.bid("A")
    st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
    st.cb(b["_urls"]["imp"])
    _, _, h = st.cb(b["_urls"]["click"])
    clid = parse_qs(urlsplit(h.get("Location", "")).query).get("cdsp_clid", [""])[0]
    sid = f"{st.run_id}-s1"
    codes = [_collect(st, pid, sid, clid) for _ in range(3)]
    conv = st.q("SELECT campaign_id, clid FROM conversions WHERE goal_id = $1 AND session_id = $2", uuid.UUID(gid), sid)
    attr = st.q("SELECT attribution_status, campaign_id FROM conversion_attributions WHERE goal_id = $1 AND clid = $2",
                uuid.UUID(gid), clid)
    ok6 = (clid == b["id"] and len(conv) == 1 and str(conv[0]["campaign_id"]) == st.campaign_id
           and len(attr) == 1 and attr[0]["attribution_status"] == "attributed")
    out = [Result("EVT-06", PASS if ok6 else FAIL,
                  f"{STAND_NOTE}: clid из 302 = bid_id, 3 одинаковых beacon -> 1 конверсия на кампанию стенда, "
                  f"статус attributed" if ok6 else
                  f"clid={clid!r} bid={b['id']}, конверсий {len(conv)}, атрибуция {[dict(r) for r in attr]}",
                  ev(codes=codes, conversions=len(conv), attribution=[dict(r) for r in attr] and str(attr[0]["attribution_status"])))]
    fake = str(uuid.uuid4())
    sid2 = f"{st.run_id}-s2"
    _collect(st, pid, sid2, fake)
    conv2 = st.q("SELECT campaign_id FROM conversions WHERE goal_id = $1 AND session_id = $2", uuid.UUID(gid), sid2)
    attr2 = st.q("SELECT attribution_status, campaign_id FROM conversion_attributions WHERE goal_id = $1 AND clid = $2",
                 uuid.UUID(gid), fake)
    ok7 = all(r["campaign_id"] is None for r in conv2) and all(
        r["campaign_id"] is None and r["attribution_status"] != "attributed" for r in attr2)
    out.append(Result("EVT-07", PASS if ok7 else FAIL,
                      f"{STAND_NOTE}: неизвестный clid -> конверсия без кампании, статус "
                      f"{[r['attribution_status'] for r in attr2]}" if ok7 else
                      f"фиктивная атрибуция: conv={[dict(r) for r in conv2]} attr={[dict(r) for r in attr2]}",
                      ev(conversions=len(conv2), statuses=[r["attribution_status"] for r in attr2])))
    return out


# --- G. Деньги ---------------------------------------------------------------------

def mon01_02(st):
    """win-режим (партнёр B): списание на nurl = clearing/1000; burl-режим (A): nurl без денег, burl списывает."""
    b = st.bid("B")
    bal0 = st.balance()
    st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
    n1, s1 = st.spend(b["id"])
    d1 = bal0 - st.balance()
    ok1 = (n1, s1, d1) == (1, CLEAR_COST, CLEAR_COST)
    b = st.bid("A")
    bal0 = st.balance()
    st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
    after_nurl = st.spend(b["id"])
    st.cb(b["_urls"]["burl"], price=CLEAR_CPM)
    n2, s2 = st.spend(b["id"])
    d2 = bal0 - st.balance()
    ok2 = after_nurl == (0, 0) and (n2, s2, d2) == (1, CLEAR_COST, CLEAR_COST)
    return [Result("MON-01", PASS if ok1 else FAIL,
                   f"{STAND_NOTE}: win-режим, clearing {CLEAR_CPM} CPM -> списано {s1} ×{n1}, баланс -{d1}",
                   ev(spend_n=n1, spend=s1, balance_delta=d1)),
            Result("MON-02", PASS if ok2 else FAIL,
                   f"{STAND_NOTE}: burl-режим, после nurl списаний {after_nurl[0]}, после burl {s2} ×{n2}, баланс -{d2}",
                   ev(after_nurl=list(map(str, after_nurl)), spend_n=n2, spend=s2, balance_delta=d2))]


def mon04(st, bids=24, dup=20):
    """Конкурентные дубли: ставки с обеих реплик bidder, по каждой dup одновременных billable-callback'ов
    на все реплики backend. Ровно одно списание на бид, сумма = bids × clearing."""
    plan = []
    for i in range(bids):
        partner = "A" if i % 2 == 0 else "B"   # A: burl-режим, B: win-режим
        b = st.bid(partner, bidder=i % len(st.a.bidder))
        if partner == "A":
            st.cb(b["_urls"]["nurl"], price=CLEAR_CPM)
        plan.append((b, "burl" if partner == "A" else "nurl"))
    bal0 = st.balance()
    jobs = [(b["_urls"][kind], backends(st)[j % len(st.a.backend)]) for b, kind in plan for j in range(dup)]
    with ThreadPoolExecutor(max_workers=48) as pool:
        codes = Counter(pool.map(lambda job: st.cb(job[0], job[1], price=CLEAR_CPM)[0], jobs))
    per_bid = {b["id"]: st.spend(b["id"]) for b, _ in plan}
    wrong = {k: list(map(str, v)) for k, v in per_bid.items() if v != (1, CLEAR_COST)}
    delta = bal0 - st.balance()
    expected = CLEAR_COST * bids
    ok = not wrong and delta == expected and set(codes) <= {200}
    return [Result("MON-04", PASS if ok else FAIL,
                   f"{STAND_NOTE}: {bids} ставок с {len(st.a.bidder)} реплик bidder, по {dup} одновременных "
                   f"billable-callback на {len(st.a.backend)} реплики backend ({len(jobs)} запросов): "
                   + (f"ровно одно списание на каждый бид, баланс -{delta} = {expected}" if ok else
                      f"бидов с неверным списанием {len(wrong)}, баланс -{delta} вместо {expected}, коды {dict(codes)}"),
                   ev(codes=dict(codes), wrong=dict(list(wrong.items())[:5]), balance_delta=delta, expected=expected))]


def mon07_09(st):
    """Нештатные цены (win-режим, партнёр B). Политика кода (F-9, money.clamp_clearing_price):
    цена <= 0, NaN/inf и не число -> HTTP 400, списания нет; больше ставки (в т.ч. 1e308) -> ставка;
    пустая цена и неподставленный макрос -> ставка (first-price default, вопрос к SSP в плане аудита).
    MON-07 PASS: все невалидные отклонены 400 без движения денег, астрономическая цена списана не выше
    ставки, 5xx нет."""
    cases = ["0", "0.0", "-5", "-inf", "1e-9", "abc", "NaN", "inf", "1e308", "", "${AUCTION_PRICE}"]
    obs = {}
    for c in cases:
        b = st.bid("B")
        bid_cost = Decimal(str(b["price"])) / 1000
        bal0 = st.balance()
        url = b["_urls"]["nurl"]
        if c == "${AUCTION_PRICE}":
            s = st.cb(url)[0]                      # макрос не подставлен
        else:
            s = st.cb(url.replace("${AUCTION_PRICE}", quote(c, safe="")))[0]
        n, sp = st.spend(b["id"])
        obs[c or "<empty>"] = {"http": s, "spend_n": n, "spend": str(sp), "balance_delta": str(bal0 - st.balance()),
                               "bid_cost": str(bid_cost)}
    server_err = {k: v for k, v in obs.items() if v["http"] >= 500}
    above_bid = {k: v for k, v in obs.items() if Decimal(v["spend"]) > Decimal(v["bid_cost"])}
    rejected_cases = ["0", "0.0", "-5", "-inf", "1e-9", "abc", "NaN", "inf"]
    not_rejected = [k for k in rejected_cases
                    if not (obs[k]["http"] == 400 and Decimal(obs[k]["balance_delta"]) == 0 and obs[k]["spend_n"] == 0)]
    huge = obs["1e308"]
    huge_ok = huge["http"] == 200 and Decimal(huge["spend"]) == Decimal(huge["bid_cost"])
    if server_err or above_bid:
        m07 = Result("MON-07", FAIL, f"{STAND_NOTE}: 5xx {list(server_err)}; списание выше ставки {list(above_bid)}", obs)
    elif not_rejected or not huge_ok:
        m07 = Result("MON-07", FAIL,
                     f"{STAND_NOTE}: не отклонены (ждали 400 без списания): {not_rejected}; "
                     f"астрономическая цена: HTTP {huge['http']}, списано {huge['spend']} при ставке {huge['bid_cost']}", obs)
    else:
        m07 = Result("MON-07", PASS,
                     f"{STAND_NOTE}: {rejected_cases} отклонены 400 без движения денег; 1e308 -> списано по ставке "
                     f"{huge['bid_cost']}; пустая цена и макрос (first-price default) вне критерия, см. MON-09", obs)
    lit = obs["${AUCTION_PRICE}"]
    ok9 = lit["http"] < 500 and Decimal(lit["spend"]) <= Decimal(lit["bid_cost"])
    m09 = Result("MON-09", PASS if ok9 else FAIL,
                 f"{STAND_NOTE}: неподставленный макрос -> HTTP {lit['http']}, списано {lit['spend']} "
                 f"(не выше ставки {lit['bid_cost']})", lit)
    return [m07, m09]


def mon11_14(st):
    """MON-11: loss освобождает резерв один раз (две реплики bidder, 3 loss подряд). MON-14: 10 гонок win||loss.
    Инвариант по завершении: резерв вернулся к исходному, avail уменьшился ровно на списанное по ledger."""
    res0, av0, led0 = st.reserved(), st.avail(), st.ledger_spend_total()
    # контроль: без loss резерв удерживается и бид в pending:bids (иначе «вернулся» ничего не доказывает)
    c = st.bid("B")
    cost_c = Decimal(str(c["price"])) / 1000
    time.sleep(1)
    res_c, pend_c = st.reserved(), st.pending(c["id"])
    ctl_ok = judge_loss_control(reserve=cost_c, res0=res0, res_bid=res_c, pending_bid=pend_c)
    st.cb(c["_urls"]["lurl"], ("bidder", 0), loss=102)
    res0, av0, led0 = st.reserved(), st.avail(), st.ledger_spend_total()   # база после уборки контроля
    b = st.bid("B")
    reserve = Decimal(str(b["price"])) / 1000
    res_bid, pend_bid = st.reserved(), st.pending(b["id"])
    codes = [st.cb(b["_urls"]["lurl"], ("bidder", i % len(st.a.bidder)), loss=102)[0] for i in range(3)]
    res_after, av_after, pend_after = st.reserved(), st.avail(), st.pending(b["id"])
    n_spend = st.spend(b["id"])[0]
    ok11 = judge_loss_release(reserve=reserve, res0=res0, res_bid=res_bid, res_after=res_after, av0=av0,
                              av_after=av_after, pending_after=pend_after, spend_n=n_spend) and pend_bid
    out = [Result("MON-11", PASS if ok11 else FAIL,
                  f"{STAND_NOTE}: резерв +{res_bid - res0} на ставку (в pending:bids), после 3 loss (обе реплики) "
                  f"{'вернулся ровно один раз, avail без изменений' if ok11 else f'res {res0}->{res_bid}->{res_after}, avail {av0}->{av_after}, pending {pend_after}, списаний {n_spend}'}",
                  ev(codes=codes, reserve=reserve, res_before=res0, res_bid=res_bid, res_after=res_after,
                     avail_before=av0, avail_after=av_after, pending_after=pend_after, spends=n_spend)),
           Result("MON-11:control", PASS if ctl_ok else FAIL,
                  f"контроль: без loss резерв удержан (+{res_c - res0} на {cost_c}) и бид в pending:bids"
                  if ctl_ok else f"контроль слепой: без loss резерв {res_c} (ждали +{cost_c}), pending={pend_c}",
                  ev(reserve=cost_c, res_held=res_c, pending=pend_c))]
    race, outcomes = [], Counter()
    for i in range(10):
        b = st.bid("B")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(st.cb, b["_urls"]["nurl"], backends(st)[i % len(st.a.backend)], CLEAR_CPM)
            fl = pool.submit(st.cb, b["_urls"]["lurl"], ("bidder", i % len(st.a.bidder)), None, 102)
            race.append((b["id"], fw.result()[0], fl.result()[0]))
    time.sleep(1)
    spends = {bid: st.spend(bid) for bid, _, _ in race}
    for v in spends.values():
        outcomes["списан" if v[0] else "не списан"] += 1
    res1, av1, led1 = st.reserved(), st.avail(), st.ledger_spend_total()
    spent = led1 - led0
    ok14 = judge_race(spends=spends, res0=res0, res1=res1, avail_delta=av0 - av1, ledger_delta=spent)
    out.append(Result("MON-14", PASS if ok14 else FAIL,
                      f"{STAND_NOTE}: 10 гонок win||loss: списаний {sum(v[0] for v in spends.values())} "
                      f"({dict(outcomes)}), резерв {res0}->{res1}, avail -{av0 - av1}, ledger +{spent}",
                      ev(res0=res0, res1=res1, avail_delta=av0 - av1, ledger_delta=spent, outcomes=dict(outcomes),
                         multi=sum(1 for v in spends.values() if v[0] > 1),
                         http=[(w, l) for _, w, l in race])))
    return out


def mon17(st):
    """test=1: ставка и все callback'и не меняют ledger, баланс и stats_hourly."""
    bal0, led0, stats0 = st.balance(), st.ledger_spend_total(), st.stats_sum()
    b = st.bid("A", test=1)
    for kind in ("nurl", "burl", "imp", "click", "view"):
        if b["_urls"][kind]:
            st.cb(b["_urls"][kind], price=CLEAR_CPM)
    ok = st.balance() == bal0 and st.ledger_spend_total() == led0 and st.stats_sum() == stats0
    return [Result("MON-17", PASS if ok else FAIL,
                   f"{STAND_NOTE}: test=1 win/burl/imp/click/view -> ledger, баланс и stats_hourly без изменений"
                   if ok else "test=1 изменил деньги/статистику", ev(events=dict(st.events(b["id"]))))]


def mon12_13(st, bid, placed_at):
    """MON-12: ставка без callback, резерв снят sweeper'ом по TTL (90 с, константа bidder, полная длительность).
    MON-13: поздний win после снятия — одно досписание по ledger, резерв не в минус (политика кода)."""
    deadline = placed_at + 90 + 30
    first_poll_pending = st.pending(bid["id"])
    while time.time() < deadline and st.pending(bid["id"]):
        time.sleep(3)
    released_in = round(time.time() - placed_at)
    pending_after = st.pending(bid["id"])
    expired_now = st.reserve_expired_total()
    exp_delta = None if expired_now is None or bid.get("_expired0") is None else expired_now - bid["_expired0"]
    ttl_set = bid.get("_ttl_set")
    ok12 = judge_ttl_release(ttl_set=ttl_set, released_in=released_in, pending_after=pending_after,
                             expired_metric_delta=exp_delta) and bid.get("_pending0") is True
    out = [Result("MON-12", PASS if ok12 else FAIL,
                  f"{STAND_NOTE}: дедлайн pending:bids = ставка + {'?' if ttl_set is None else format(ttl_set, '.0f')} с, резерв без callback снят через "
                  f"{'<= ' if not first_poll_pending else '~'}{released_in} с (TTL 90 с + тик sweeper 5 с), "
                  f"bidder_reserve_expired_total +{exp_delta}",
                  ev(released_in_s=released_in, ttl_set_s=ttl_set, pending_at_placement=bid.get("_pending0"),
                     pending_at_first_poll=first_poll_pending, pending_after=pending_after,
                     reserve_expired_delta=exp_delta))]
    res0, av0, led0 = st.reserved(), st.avail(), st.ledger_spend_total()
    codes = [st.cb(bid["_urls"]["nurl"], via, price=CLEAR_CPM)[0] for via in backends(st) * 2]
    n, s = st.spend(bid["id"])
    res1, av1, led1 = st.reserved(), st.avail(), st.ledger_spend_total()
    ok13 = judge_late_win(spend=(n, s), cost=CLEAR_COST, res0=res0, res1=res1, avail_delta=av0 - av1,
                          ledger_delta=led1 - led0)
    out.append(Result("MON-13", PASS if ok13 else FAIL,
                      f"{STAND_NOTE}: поздний win после снятия резерва (4 вызова на 2 реплики) -> одно досписание {s}, "
                      f"резерв {res0}->{res1}, avail -{av0 - av1}, ledger +{led1 - led0} "
                      f"(политика: поставленный показ оплачивается). Поздний burl (режим burl) не проверяется: см. план",
                      ev(codes=codes, spend_n=n, spend=s, res0=res0, res1=res1, avail_delta=av0 - av1,
                         ledger_delta=led1 - led0)))
    return out


SCENARIOS = (evt01, evt02, evt03, evt04_mon03, evt05, evt06_07, mon01_02, mon04, mon07_09, mon17)


def wait_drain(st, limit=150, quiet=60):
    """Ждём, пока sweeper не снимет ни одного чужого резерва в ближайшие `quiet` секунд.
    Пустой pending не требуем: бид burl-партнёра после win законно держит резерв до окна burl.
    pending:burl снимает cron backend (scheduler); без scheduler на стенде он резервы не трогает."""
    def due():
        return st.r.zcount("pending:bids", "-inf", time.time() + quiet)

    t0 = time.time()
    while due() and time.time() - t0 < limit:
        time.sleep(3)
    return due() == 0


def guard(a):
    if os.environ.get("CENTRALDSP_TEST_MODE") != "1" or os.environ.get("CDSP_STAND_TEST0") != "1":
        return "задайте CENTRALDSP_TEST_MODE=1 и CDSP_STAND_TEST0=1 (прогон двигает деньги, test=0)"
    for u in [*a.bidder, *a.backend, a.proxy, a.dsn, a.redis]:
        if (urlsplit(u).hostname or "") not in LOOPBACK:
            return f"только изолированный локальный стенд: {urlsplit(u).hostname!r} не loopback"
    if "stand" not in urlsplit(a.dsn).path:
        return "имя БД должно содержать 'stand'"
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stand-file", required=True)
    p.add_argument("--dsn", required=True)
    p.add_argument("--redis", required=True)
    p.add_argument("--bidder", action="append", required=True)
    p.add_argument("--backend", action="append", required=True)
    p.add_argument("--proxy", required=True)
    p.add_argument("--proxy-host", required=True)
    p.add_argument("--run-id", default="h" + time.strftime("%H%M%S"))
    p.add_argument("--json-out")
    p.add_argument("--only", action="append", choices=[f.__name__ for f in (*SCENARIOS, mon11_14, mon12_13)],
                   help="запустить только эти сценарии (повторяемый)")
    a = p.parse_args(argv)
    want = lambda fn: not a.only or fn.__name__ in a.only  # noqa: E731
    if (why := guard(a)):
        print(f"guard: {why}", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    st = Stand(a, json.loads(Path(a.stand_file).read_text()))
    st.q("UPDATE supply_partners SET billing_event = 'win' WHERE id = $1", uuid.UUID(st.stand["partners"]["B"]["id"]))
    print(f"[{a.run_id}] B -> billing_event=win; ждём кэш режима (61 с) и пустой pending:bids")
    time.sleep(61)
    results = []
    try:
        if want(mon11_14):
            if not wait_drain(st):
                results += [Result(i, NOT_TESTED, "sweeper снимает чужие резервы в окне сценария: дельта неточна")
                            for i in ("MON-11", "MON-14")]
            else:
                results += mon11_14(st)
        if want(mon12_13):
            expired0 = st.reserve_expired_total()
            late = st.bid("B")
            placed = time.time()
            score = st.r.zscore("pending:bids", late["id"])
            late.update(_pending0=score is not None, _ttl_set=None if score is None else score - placed,
                        _expired0=expired0)
        for fn in SCENARIOS:
            if not want(fn):
                continue
            try:
                results += fn(st)
            except Exception as e:  # noqa: BLE001 — сценарий упал = FAIL с причиной, прогон продолжается
                results.append(Result(fn.__name__.upper(), FAIL, f"сценарий упал: {type(e).__name__}: {e}"))
            print(f"[{a.run_id}] {fn.__name__}: " + ", ".join(f"{r.id}={r.status}" for r in results[-3:]))
        if want(mon12_13):
            results += mon12_13(st, late, placed)
        if not a.only:
            results.append(Result("EVT-08", NOT_TESTED, "нужен E2E (браузер) по публичному отчёту"))
    finally:
        st.q("UPDATE supply_partners SET billing_event = 'burl' WHERE id = $1",
             uuid.UUID(st.stand["partners"]["B"]["id"]))
        st.close()
    verdict = overall(results)
    for r in results:
        print(f"{r.status:11} {r.id:7} {r.detail}")
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "stand": STAND_NOTE, "test": 0, "verdict": verdict,
                                   "bidders": len(a.bidder), "backends": len(a.backend)})
    print(f"verdict: {verdict}")
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
