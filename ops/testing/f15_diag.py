#!/usr/bin/env python3
"""F-15 (диагностика, НЕ проверка): после SIGKILL backend bidder долго отвечает 204.

Поток ставок test=0 -> SIGKILL backend -> `up -d --wait` (как в STA-02) -> 10 минут раз в 10 с
снимаем всё, что может объяснить 204, и пишем JSON-таймлайн. Ничего не слабляет и не маскирует:
вердикт делает человек по артефакту; `summary.hints` только подсказка по четырём гипотезам плана.

Снимается каждый тик, на каждой реплике bidder:
  probe            ответ на ставку (200/204/0), раздельно по репликам
  no_bid           bidder_no_bid_total по причинам (накопительно) и дельта к предыдущему тику
  feed             bidder_feed_{age_seconds,campaigns,stale,refresh_errors_total}, bidder_ready, reserve_pending
  log              число строк «feed ... refresh failed» / «feed refreshed» в логе bidder и последняя ошибка
и по стенду:
  backend_feed     GET /rtb-feed/campaigns: код, число кандидатов, есть ли кампания стенда, время ответа
  redis            res/avail кампании и рекламодателя, размер pending:bids, число freq*/freqinf* ключей кампании

Режимы:  --stream continuous | until-kill   (поток ставок идёт весь опыт / прекращается в момент SIGKILL)
         --prelude none | restart           (перед SIGKILL как в STA-02: graceful restart под потоком)

Только на изолированном стенде (loopback, COMPOSE_PROJECT_NAME=centraldsp-ci-stand-*), как stand_stats.py.
Exit: 0 если опыт проведён (диагностика не имеет PASS/FAIL), 2 при нарушении охранных условий.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from simclient import TOKEN_HEADER, make_bid_request  # noqa: E402
from stand_events import Stand, guard, http  # noqa: E402

SAMPLE_EVERY_S = 10
OBSERVE_S = 600
BASELINE_TICKS = 3
FEED_GAUGES = ("bidder_feed_age_seconds", "bidder_feed_campaigns", "bidder_feed_stale",
               "bidder_feed_refresh_errors_total", "bidder_ready", "bidder_reserve_pending")


def dc(*args, timeout=300):
    subprocess.run(["docker", "compose", *args], check=True, timeout=timeout)


def metrics_text(base):
    try:
        return urllib.request.urlopen(base.rstrip("/") + "/metrics", timeout=5).read().decode()
    except Exception as e:  # noqa: BLE001
        return f"# error {type(e).__name__}"


def parse_metrics(text):
    gauges = {}
    for name in FEED_GAUGES:
        m = re.search(rf"^{name} ([0-9.eE+-]+)$", text, re.M)
        gauges[name] = float(m.group(1)) if m else None
    nobid = {m.group(1): int(m.group(2)) for m in re.finditer(r'^bidder_no_bid_total\{reason="([^"]+)"\} (\d+)', text, re.M)}
    return gauges, nobid


class Stream:
    """Фоновый поток ставок test=0 партнёра A на обе реплики; статусы считаем, не роняем."""

    def __init__(self, st, pause=0.5, workers=2):
        self.st, self.pause = st, pause
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.codes = Counter()
        self.threads = [threading.Thread(target=self._run, args=(i,), daemon=True) for i in range(workers)]

    def _run(self, w):
        p = self.st.stand["partners"]["A"]
        n = 0
        while not self.stop.is_set():
            req = make_bid_request(self.st.run_id)
            req["test"] = 0
            replica = (w + n) % len(self.st.a.bidder)
            n += 1
            code, _, _ = http("POST", f"{self.st.a.bidder[replica]}/rtb/bid/{p['endpoint_key']}", json.dumps(req).encode(),
                              {"Content-Type": "application/json", TOKEN_HEADER: p["token"]})
            with self.lock:
                self.codes[code] += 1
            self.stop.wait(self.pause)

    def start(self):
        for t in self.threads:
            t.start()

    def halt(self):
        self.stop.set()

    def take(self):
        with self.lock:
            out = dict(self.codes)
            self.codes.clear()
        return out


def probe(st, replica):
    p = st.stand["partners"]["A"]
    req = make_bid_request(st.run_id)
    req["test"] = 0
    code, _, _ = http("POST", f"{st.a.bidder[replica]}/rtb/bid/{p['endpoint_key']}", json.dumps(req).encode(),
                      {"Content-Type": "application/json", TOKEN_HEADER: p["token"]})
    return code


def feed_log_state():
    try:
        out = subprocess.run(["docker", "compose", "logs", "--no-color", "bidder-go"], capture_output=True, text=True,
                             timeout=60).stdout
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}
    lines = out.splitlines()
    failed = [ln for ln in lines if re.search(r"feed (campaigns|partners|geo) refresh failed", ln)]
    refreshed = [ln for ln in lines if "feed refreshed" in ln]
    return {"refresh_failed": len(failed), "refreshed": len(refreshed),
            "last_failed": failed[-1][-240:] if failed else None, "last_refreshed": refreshed[-1][-160:] if refreshed else None}


def backend_feed(st, backend, token, camp):
    t = time.monotonic()
    code, body, _ = http("GET", backend.rstrip("/") + "/rtb-feed/campaigns", None, {"Authorization": f"Bearer {token}"}, timeout=8)
    out = {"code": code, "ms": round((time.monotonic() - t) * 1000), "candidates": None, "stand_campaign": None}
    if code == 200:
        try:
            cands = json.loads(body).get("candidates") or []
            out["candidates"] = len(cands)
            out["stand_campaign"] = any(str(c.get("campaign_id")) == str(camp) for c in cands)
        except ValueError:
            out["candidates"] = "bad json"
    return out


def redis_state(st):
    r, camp, adv = st.r, st.campaign_id, st.advertiser_id

    def num(key):
        v = r.get(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return v

    def size(key):
        kind = r.type(key)
        return {"zset": r.zcard, "list": r.llen, "hash": r.hlen, "set": r.scard, "stream": r.xlen}.get(kind, lambda k: int(r.exists(k)))(key)

    def count(pattern):
        return sum(1 for _ in r.scan_iter(match=pattern, count=500))

    return {"res_camp": num(f"res:camp:{camp}"), "avail_camp": num(f"avail:camp:{camp}"),
            "res_adv": num(f"res:adv:{adv}"), "avail_adv": num(f"avail:adv:{adv}"),
            "pending_bids": size("pending:bids"), "freq_keys": count(f"freq:{camp}:*"), "freqinf_keys": count(f"freqinf:{camp}:*")}


def snapshot(st, a, token, stream, prev_nobid, t_rel, phase):
    row = {"t": round(t_rel, 1), "phase": phase, "stream_codes": stream.take() if stream else {}, "replicas": []}
    for i, b in enumerate(a.bidder):
        gauges, nobid = parse_metrics(metrics_text(b))
        prev = prev_nobid.get(i, {})
        delta = {k: v - prev.get(k, 0) for k, v in nobid.items() if v - prev.get(k, 0)}
        prev_nobid[i] = nobid
        row["replicas"].append({"probe": probe(st, i), "feed": gauges, "no_bid_total": nobid, "no_bid_delta": delta})
    row["bidder_log"] = feed_log_state()
    row["backend_feed"] = backend_feed(st, a.backend[0], token, st.campaign_id)
    try:
        row["redis"] = redis_state(st)
    except Exception as e:  # noqa: BLE001
        row["redis"] = {"error": type(e).__name__}
    return row


def summarize(timeline, up_at):
    after = [r for r in timeline if r["phase"] == "after_up"]
    n = len(after[0]["replicas"]) if after else 0
    first_200 = []
    for i in range(n):
        hit = next((r["t"] - up_at for r in after if r["replicas"][i]["probe"] == 200), None)
        first_200.append(None if hit is None else round(hit, 1))
    reasons = Counter()
    for r in after:
        for rep in r["replicas"]:
            reasons.update(rep["no_bid_delta"])
    feeds = [rep["feed"] for r in after for rep in r["replicas"]]
    stale = sum(1 for f in feeds if f.get("bidder_feed_stale"))
    camps = [f.get("bidder_feed_campaigns") for f in feeds if f.get("bidder_feed_campaigns") is not None]
    ages = [f.get("bidder_feed_age_seconds") for f in feeds if f.get("bidder_feed_age_seconds") is not None]
    bf = [r["backend_feed"] for r in after]
    hints = []
    if all(v is None for v in first_200):
        hints.append("bidder не вернулся к 200 ни на одной реплике за окно наблюдения")
    elif any(v is None for v in first_200):
        hints.append("часть реплик не вернулась к 200")
    top = reasons.most_common(1)[0][0] if reasons else None
    if top == "no_candidates" and not stale:
        if bf and all(b["code"] == 200 and (b["candidates"] or 0) > 0 and b.get("stand_campaign") for b in bf[3:] or bf):
            hints.append("H1: no_candidates при свежем фиде и непустом backend-фиде: смотри res/avail/freq в redis")
        elif camps and min(camps) == 0:
            hints.append("H4: bidder принял пустой снапшот (bidder_feed_campaigns=0) без ошибок рефреша")
    if bf and any(b["code"] == 200 and not b["candidates"] for b in bf):
        hints.append("H2: backend отдаёт 200 с пустым списком кампаний после рестарта")
    if stale:
        hints.append(f"фид был stale на {stale} замерах реплик (bidder_feed_stale=1): MaxAge={os.environ.get('FEED_MAX_AGE', '120s по умолчанию')}")
    if top and top not in ("no_candidates",):
        hints.append(f"H3/другое: преобладающая причина no-bid после старта backend: {top}")
    return {"first_200_after_backend_up_s": first_200, "no_bid_reasons_after_up": dict(reasons),
            "feed_stale_samples": stale, "min_feed_campaigns": min(camps) if camps else None,
            "max_feed_age_s": max(ages) if ages else None,
            "backend_feed_codes_after_up": dict(Counter(b["code"] for b in bf)),
            "refresh_failed_final": after[-1]["bidder_log"].get("refresh_failed") if after else None, "hints": hints}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stand-file", required=True)
    p.add_argument("--dsn", required=True)
    p.add_argument("--redis", required=True)
    p.add_argument("--bidder", action="append", required=True)
    p.add_argument("--backend", action="append", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--stream", choices=["continuous", "until-kill"], default="continuous")
    p.add_argument("--prelude", choices=["none", "restart"], default="none")
    p.add_argument("--observe-s", type=int, default=OBSERVE_S)
    p.add_argument("--json-out", required=True)
    a = p.parse_args(argv)
    a.proxy, a.proxy_host = "http://127.0.0.1:1", "x"
    if (why := guard(a)):
        print(f"guard: {why}", file=sys.stderr)
        return 2
    if not os.environ.get("COMPOSE_PROJECT_NAME", "").startswith("centraldsp-ci-stand-"):
        print("guard: COMPOSE_PROJECT_NAME должен начинаться с centraldsp-ci-stand-", file=sys.stderr)
        return 2
    token = os.environ.get("RTB_API_TOKEN")
    if not token:
        print("guard: нужен RTB_API_TOKEN (источник: ops/tests/stand.env)", file=sys.stderr)
        return 2
    st = Stand(a, json.loads(Path(a.stand_file).read_text()))
    timeline, prev_nobid, marks = [], {}, {}
    stream = Stream(st)
    t_zero = time.monotonic()
    rel = lambda: time.monotonic() - t_zero  # noqa: E731
    try:
        stream.start()
        time.sleep(15)
        if a.prelude == "restart":
            marks["prelude_restart_at"] = round(rel(), 1)
            dc("restart", "backend")
            time.sleep(30)
        for _ in range(BASELINE_TICKS):
            timeline.append(snapshot(st, a, token, stream, prev_nobid, rel(), "baseline"))
            time.sleep(SAMPLE_EVERY_S)

        def kill_and_up():
            marks["kill_at"] = round(rel(), 1)
            dc("kill", "-s", "SIGKILL", "backend")
            time.sleep(3)
            dc("up", "-d", "--wait", "--wait-timeout", "180", "backend")
            marks["backend_up_at"] = round(rel(), 1)

        worker = threading.Thread(target=kill_and_up)
        worker.start()
        if a.stream == "until-kill":
            while "kill_at" not in marks:
                time.sleep(0.05)
            stream.halt()
        while "backend_up_at" not in marks or rel() < marks["backend_up_at"] + a.observe_s:
            phase = "after_up" if "backend_up_at" in marks else "backend_down"
            row = snapshot(st, a, token, stream, prev_nobid, rel(), phase)
            timeline.append(row)
            print(f"t={row['t']:7.1f} {phase:12} probe={[r['probe'] for r in row['replicas']]} "
                  f"feed_campaigns={[r['feed'].get('bidder_feed_campaigns') for r in row['replicas']]} "
                  f"stale={[r['feed'].get('bidder_feed_stale') for r in row['replicas']]} "
                  f"backend_feed={row['backend_feed']['code']}/{row['backend_feed']['candidates']} "
                  f"nobid+={[r['no_bid_delta'] for r in row['replicas']]}", flush=True)
            time.sleep(SAMPLE_EVERY_S)
        worker.join()
    finally:
        stream.halt()
        try:
            dc("up", "-d", "--wait", "--wait-timeout", "180", "backend")
        except Exception as e:  # noqa: BLE001
            print(f"restore: {e}", file=sys.stderr)
        try:
            st.close()
        except Exception:  # noqa: BLE001
            pass
    summary = summarize(timeline, marks.get("backend_up_at", 0.0))
    out = {"meta": {"run_id": a.run_id, "stream": a.stream, "prelude": a.prelude, "sample_every_s": SAMPLE_EVERY_S,
                    "observe_s": a.observe_s, "marks_s": marks, "feed_max_age": os.environ.get("FEED_MAX_AGE", "120s (compose default)")},
           "summary": summary, "timeline": timeline}
    Path(a.json_out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"marks": marks, **summary}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
