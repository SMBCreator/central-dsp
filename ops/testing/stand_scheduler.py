#!/usr/bin/env python3
"""SCH-02 (две реплики scheduler) и поздний burl через scheduler (MON-13) на стенде compose.

Запускается ПОСЛЕДНИМ шагом Stand: меняет число реплик scheduler и останавливает его.
Нужны те же guard-переменные, что у stand_events.py, и COMPOSE_FILE/COMPOSE_PROJECT_NAME стенда.

Что трогается и возвращается:
  - scheduler: --scale 2 -> 1, stop -> start (другие сервисы не пересоздаются);
  - scheduled_jobs: только next_run_at задачи id_sync_purge (без ID_SYNC_ENABLED это no-op);
  - pending:burl: дедлайн только собственного бида этого прогона (BURL_TTL стенда не меняется).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from sched_judges import (judge_expired, judge_held_without_scheduler, judge_late_burl,  # noqa: E402
                          judge_single_run)
from stand_events import CLEAR_COST, CLEAR_CPM, STAND_NOTE, Stand, ev, guard, http, wait_drain  # noqa: E402

JOB = "id_sync_purge"
ROUNDS = 5


def compose(*args: str) -> str:
    return subprocess.run(["docker", "compose", *args], check=True, capture_output=True, text=True).stdout


def wait_for(check, timeout: float, step: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(step)
    return bool(check())


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def scheduler_logs(since: str) -> list[str]:
    return compose("logs", "--no-color", "--since", since, "scheduler").splitlines()


def executions(since: str) -> list[str]:
    return [line for line in scheduler_logs(since) if f"job {JOB} " in line]


def runs_total(st: Stand) -> int:
    return int(st.val("SELECT runs_total FROM scheduled_jobs WHERE name = $1", JOB))


def trigger(st: Stand, contend: bool) -> int:
    """next_run_at = now(). contend: держим табличную блокировку дольше тика, чтобы захват обеих
    реплик встал в очередь и выполнился одновременно. -> число ждущих захватов."""
    sql = "UPDATE scheduled_jobs SET next_run_at = now() WHERE name = $1"
    if not contend:
        st.q(sql, JOB)
        return 0
    st.q("BEGIN")
    try:
        st.q("LOCK TABLE scheduled_jobs IN EXCLUSIVE MODE")
        st.q(sql, JOB)

        def waiting() -> int:
            # Тик начинается с INSERT (ensure_seed), поэтому реплика встаёт в очередь на таблицу раньше захвата:
            # считаем разные контейнеры, ждущие блокировку scheduled_jobs, а не конкретный запрос.
            st.q("SELECT pg_stat_clear_snapshot()")
            return int(st.val("SELECT count(DISTINCT a.client_addr) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                              "WHERE l.relation = 'scheduled_jobs'::regclass AND NOT l.granted "
                              "AND a.pid <> pg_backend_pid()"))

        wait_for(lambda: waiting() >= 2, 40, 1)
        contenders = waiting()
        st.q("COMMIT")
    except BaseException:
        st.q("ROLLBACK")
        raise
    return contenders


def one_round(st: Stand, contend: bool) -> dict:
    before, since = runs_total(st), now_iso()
    contenders = trigger(st, contend)
    wait_for(lambda: runs_total(st) > before, 45)
    time.sleep(20)  # ещё один тик обеих реплик: второй запуск того же расписания должен успеть проявиться
    return {"runs_delta": runs_total(st) - before, "executions": len(executions(since)), "contenders": contenders}


def sch02(st: Stand) -> list[Result]:
    since = now_iso()
    compose("up", "-d", "--no-deps", "--no-recreate", "--scale", "scheduler=2", "scheduler")
    try:
        ids = compose("ps", "-q", "scheduler").split()
        started = wait_for(lambda: any("scheduler-2" in l and " started:" in l for l in scheduler_logs(since)), 90)
        if len(ids) != 2 or not started:
            return [Result("SCH-02", NOT_TESTED, f"вторая реплика не поднялась (контейнеров {len(ids)})")]
        time.sleep(20)
        rounds = [one_round(st, contend=True) for _ in range(ROUNDS)]
        problems = [f"раунд {i + 1}: {p}" for i, r in enumerate(rounds) for p in judge_single_run(**r)]
        # Контроль детектора: два запуска подряд обязаны быть замечены как «не одно выполнение».
        before, mark = runs_total(st), now_iso()
        for i in range(2):
            trigger(st, contend=False)
            wait_for(lambda: runs_total(st) >= before + i + 1, 45)
        control = {"runs_delta": runs_total(st) - before, "executions": len(executions(mark)), "contenders": 2}
        if not judge_single_run(**control):
            problems.append(f"контроль не сработал: два запуска приняты за один {control}")
        return [Result("SCH-02", PASS if not problems else FAIL,
                       f"{STAND_NOTE}: 2 реплики scheduler, {ROUNDS} раундов одновременного захвата: "
                       f"выполнений {[r['executions'] for r in rounds]}, ждущих захватов "
                       f"{[r['contenders'] for r in rounds]}; контроль из двух запусков: {control['executions']} выполнения"
                       + (f"; {problems}" if problems else ""),
                       ev(rounds=rounds, control=control))]
    finally:
        compose("up", "-d", "--no-deps", "--no-recreate", "--scale", "scheduler=1", "scheduler")


def bidder_counters(st: Stand) -> list[dict]:
    """Счётчики отказов каждой реплики bidder: для разбора 204 (F-15)."""
    out = []
    for base in st.a.bidder:
        code, body, _ = http("GET", f"{base}/metrics")
        values = {}
        for line in body.decode(errors="replace").splitlines() if code == 200 else []:
            if line.startswith("bidder_") and any(k in line for k in ("no_bid", "reject", "prefilter", "feed")):
                name, _, value = line.rpartition(" ")
                values[name] = float(value)
        out.append(values)
    return out


def can_bid(st: Stand) -> bool:
    try:
        st.bid("A", test=1)
        return True
    except RuntimeError:
        return False


def plain(value):
    """Decimal во вложенных evidence -> строка: иначе report.dump обрывает JSON на середине."""
    return json.loads(json.dumps(value, default=str))


def campaign_state(st: Stand) -> dict:
    """Что видят БД и фид про кампанию стенда: статусы креативов и число её кандидатов в фиде."""
    statuses = {r["status"]: r["n"] for r in st.q(
        "SELECT status, count(*) AS n FROM creatives WHERE campaign_id = $1 GROUP BY 1", st.campaign_id)}
    code, body, _ = http("GET", f"{st.a.backend[0]}/rtb-feed/campaigns",
                         headers={"Authorization": f"Bearer {os.environ['RTB_API_TOKEN']}"})
    data = json.loads(body) if code == 200 else []
    items = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), [])
    return {"creatives": statuses, "feed_code": code, "feed_total": len(items),
            "feed_of_campaign": sum(str(st.campaign_id) in json.dumps(c) for c in items)}


def no_bid_finding(st: Stand, why: str, limit: int) -> list[Result]:
    """204 без объяснения (открытая F-15): отдельный FAIL с причинами отказа и временем восстановления."""
    before = bidder_counters(st)
    started = time.time()
    for _ in range(5):
        can_bid(st)
    delta = [{k: v - b.get(k, 0) for k, v in a.items() if v != b.get(k, 0)} for a, b in zip(bidder_counters(st), before)]
    recovered = wait_for(lambda: can_bid(st), limit, 15)
    waited = round(time.time() - started)
    return [Result("F-15", FAIL, f"{STAND_NOTE}: 204 {why}; "
                   + (f"200 вернулся через {waited} с" if recovered else f"200 не вернулся за {waited} с")
                   + f"; прирост счётчиков реплик {delta}",
                   ev(delta=delta, state=campaign_state(st), recovered=recovered, waited_s=waited))]


def ensure_stand_bids(st: Stand) -> list[Result]:
    """Предусловие денежной проверки: кампания засева торгуется.

    E2E архивирует креатив засева и свои креативы. Пока backend недоступен (STA-05/02), bidder торгует
    по старому снимку, а после refresh у кампании нет креатива: 204 (так выглядела F-15). Здесь это
    проверяется, а не предполагается: креатива и кандидата в фиде нет -> возврат креатива засева обязан
    вернуть ставку не позже тикера фида (30 с + 5 с). Иначе, или если креатив есть, а ставки нет, - FAIL F-15.
    """
    if can_bid(st) and can_bid(st):
        return []
    state = campaign_state(st)
    if state["creatives"].get("approved") or state["feed_code"] != 200 or state["feed_of_campaign"]:
        return no_bid_finding(st, f"при активном креативе или кандидате в фиде ({state})", 600)
    st.q("UPDATE creatives SET status = 'approved' WHERE id = $1", uuid.UUID(st.stand["creative_id"]))
    started = time.time()
    if not wait_for(lambda: can_bid(st), 35, 3):
        return no_bid_finding(st, f"и после возврата креатива засева ({state})", 600)
    return [Result("F-15-CAUSE", PASS,
                   f"{STAND_NOTE}: 204 объяснён: у кампании засева не было активного креатива (статусы {state['creatives']}, "
                   f"кандидатов кампании в фиде {state['feed_of_campaign']} из {state['feed_total']}); после возврата креатива "
                   f"засева ставка через {time.time() - started:.0f} с",
                   ev(state=state, seconds=round(time.time() - started, 1)))]


def late_burl(st: Stand) -> list[Result]:
    def others_due() -> int:
        return st.r.zcount("pending:burl", "-inf", time.time() + 240)

    if not wait_drain(st) or not wait_for(lambda: others_due() == 0, 30):
        return [Result("MON-13", NOT_TESTED, "чужие резервы истекают в окне сценария: дельта неточна")]

    finding = ensure_stand_bids(st)
    if not can_bid(st):
        return finding + [Result("MON-13", NOT_TESTED, "bidder так и не вернул ставку (F-15)")]

    res0 = st.reserved()
    bid = st.bid("A")
    urls = bid["_urls"]
    code, _, _ = st.cb(urls["nurl"], price=CLEAR_CPM)
    res_bid = st.reserved() - res0

    def in_burl_queue() -> bool:
        return st.r.zscore("pending:burl", bid["id"]) is not None

    if code != 200 or not in_burl_queue() or st.spend(bid["id"])[0]:
        return finding + [Result("MON-13", FAIL, f"после nurl бид не в pending:burl или уже списан (код {code})")]

    compose("stop", "scheduler")
    try:
        st.r.zadd("pending:burl", {bid["id"]: time.time() - 1}, xx=True)
        time.sleep(75)
        held = {"still_pending": in_burl_queue(), "expired_events": st.events(bid["id"]).get("win_expired", 0),
                "reserve_held": st.reserved() - res0, "cost": res_bid}
    finally:
        compose("start", "scheduler")
    wait_for(lambda: not in_burl_queue() and st.events(bid["id"]).get("win_expired", 0) > 0, 120)
    expired = {"pending": in_burl_queue(), "expired_events": st.events(bid["id"]).get("win_expired", 0),
               "spend_n": st.spend(bid["id"])[0], "reserve_left": st.reserved() - res0}

    avail0, ledger0 = st.avail(), st.ledger_spend_total()
    replies = [st.cb(urls["burl"], price=CLEAR_CPM) for _ in range(2)]
    n, spent = st.spend(bid["id"])
    late = {"codes": [c for c, _, _ in replies], "late": json.loads(replies[0][1]).get("late"), "spend_n": n,
            "spend": spent, "cost": CLEAR_COST,
            "billable_late": int(st.val("SELECT count(*) FROM bid_events WHERE bid_id = $1 "
                                        "AND event_type = 'billable' AND late", bid["id"])),
            "ledger_delta": st.ledger_spend_total() - ledger0, "avail_delta": st.avail() - avail0,
            "reserve_left": st.reserved() - res0}

    # Контроль детектора: burl вовремя обязан отличаться от позднего (late=false).
    on_time = st.bid("A")
    st.cb(on_time["_urls"]["nurl"], price=CLEAR_CPM)
    _, body, _ = st.cb(on_time["_urls"]["burl"], price=CLEAR_CPM)
    control_late = json.loads(body).get("late")

    problems = (judge_held_without_scheduler(**held) + judge_expired(**expired) + judge_late_burl(**late))
    if res_bid <= Decimal(0):
        problems.append(f"nurl не удержал резерв: {res_bid}")
    if control_late is not False:
        problems.append(f"контроль: burl вовремя вернул late={control_late}")
    return finding + [Result("MON-13", PASS if not problems else FAIL,
                   f"{STAND_NOTE}: поздний burl. Без scheduler 75 с бид остаётся в pending:burl, резерв {held['reserve_held']}; "
                   f"после старта scheduler win_expired {expired['expired_events']}, резерв {expired['reserve_left']}, "
                   f"списаний {expired['spend_n']}; поздний burl ×2: late={late['late']}, списаний {n} на {spent}, "
                   f"ledger +{late['ledger_delta']}, резерв {late['reserve_left']}; контроль вовремя: late={control_late}"
                   + (f"; {problems}" if problems else ""),
                   plain({"held": held, "expired": expired, "late": late, "control_late": control_late}))]


SCENARIOS = (sch02, late_burl)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stand-file", required=True)
    p.add_argument("--dsn", required=True)
    p.add_argument("--redis", required=True)
    p.add_argument("--bidder", action="append", required=True)
    p.add_argument("--backend", action="append", required=True)
    p.add_argument("--proxy", required=True)
    p.add_argument("--proxy-host", required=True)
    p.add_argument("--run-id", default="m" + time.strftime("%H%M%S"))
    p.add_argument("--json-out")
    a = p.parse_args(argv)
    if (why := guard(a)) or not os.environ.get("COMPOSE_PROJECT_NAME", "").startswith("centraldsp-ci-"):
        print(f"guard: {why or 'только проект centraldsp-ci-*'}", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    st = Stand(a, json.loads(Path(a.stand_file).read_text()))
    results = []
    try:
        for fn in SCENARIOS:
            try:
                results += fn(st)
            except Exception as e:  # noqa: BLE001 — сценарий упал = FAIL с причиной
                results.append(Result({"sch02": "SCH-02", "late_burl": "MON-13"}[fn.__name__], FAIL,
                                      f"сценарий упал: {type(e).__name__}: {e}"))
    finally:
        st.close()
    verdict = overall(results)
    for r in results:
        print(f"{r.status:11} {r.id:7} {r.detail}")
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "stand": STAND_NOTE, "test": 0, "verdict": verdict})
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
