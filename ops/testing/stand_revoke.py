#!/usr/bin/env python3
"""SSP-10 на нескольких репликах bidder: отзыв токена действует сразу везде (F-8).

Проверка идёт через публичный API кабинета и прямые адреса реплик bidder:

  1. создаёт партнёра, выпускает токен, заменяет его (старый живёт в окне ротации);
  2. ждёт, пока ВСЕ реплики примут и текущий, и предыдущий токен (плановый рефреш фида);
  3. DELETE /supply-partners/{id}/token;
  4. после ответа на DELETE опрашивает каждую реплику обоими токенами и фиксирует,
     через сколько секунд токен отвергнут. PASS только если везде <= REVOKE_DEADLINE_S.

Порог REVOKE_DEADLINE_S не настраивается: критерий SSP-10 — «мгновенно» (docs/audit/
pre_ssp_test_audit.md). Все запросы к bidder идут с test=1: бюджет не резервируется.

    CENTRALDSP_TEST_MODE=1 python ops/testing/stand_revoke.py \\
        --api-url http://127.0.0.1:18000 \\
        --bidder http://127.0.0.1:18090 --bidder http://127.0.0.1:18091 \\
        --run-id r1 --json-out /tmp/report-ssp10.json

Только loopback-адреса (изолированный стенд). Партнёр и пользователь помечены run_id;
партнёр удаляется в конце. Токены не печатаются и не попадают в отчёт.
Нужна пустая БД стенда (первый пользователь = superadmin) либо --admin-email/--admin-password.
Exit: 0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED (как run_suite.py).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump  # noqa: E402
from seed_stand import PW, Api  # noqa: E402
from simclient import TOKEN_HEADER, http, make_bid_request  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
REVOKE_DEADLINE_S = 1.0   # критерий SSP-10; намеренно не параметр командной строки
POLL_S = 0.02
WARMUP_S = 45.0           # плановый рефреш фида 30 с + запас
OBSERVE_S = 45.0          # сколько ждать отказа, чтобы измерить фактическую задержку


def probe(bidder, endpoint_key, token, run_id):
    """accepted — токен принят (200/204); rejected — 403/404; прочее — ошибка стенда."""
    body = json.dumps(make_bid_request(run_id)).encode()
    status, _ = http("POST", f"{bidder}/rtb/bid/{endpoint_key}", body,
                     {"Content-Type": "application/json", TOKEN_HEADER: token}, timeout=3.0)
    if status in (200, 204):
        return "accepted"
    if status in (403, 404):
        return "rejected"
    return f"error:{status}"


def wait_until_all(bidders, endpoint_key, tokens, run_id, want, timeout):
    """Ждёт, пока все реплики дадут `want` по всем токенам. True/False."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(probe(b, endpoint_key, t, run_id) == want for b in bidders for t in tokens):
            return True
        time.sleep(0.25)
    return False


def measure(api, bidders, run_id, observe_s=OBSERVE_S, warmup_s=WARMUP_S):
    """Возвращает Result SSP-10. api — seed_stand.Api с уже выполненным входом администратора."""
    partner = api.call("POST", "/supply-partners", {"name": f"cdsp-test {run_id} ssp10-replicas"})
    pid, key = partner["id"], partner["endpoint_key"]
    try:
        tok_old = api.call("POST", f"/supply-partners/{pid}/token")["token"]
        api.call("PATCH", f"/supply-partners/{pid}", {"status": "active"})
        tok_cur = api.call("POST", f"/supply-partners/{pid}/token")["token"]  # tok_old уходит в окно ротации

        if not wait_until_all(bidders, key, (tok_old, tok_cur), run_id, "accepted", warmup_s):
            return Result("SSP-10", NOT_TESTED,
                          f"за {warmup_s:.0f} с не все реплики приняли оба токена: проверка до отзыва невозможна")

        tokens = {"current": tok_cur, "previous": tok_old}
        # DELETE: заголовки ответа нужны для X-Bidder-Reload, поэтому прямой вызов.
        req = urllib.request.Request(f"{api.base}/supply-partners/{pid}/token", method="DELETE",
                                     headers={"Cookie": api.cookie, "Origin": api.base})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                status, reload_hdr = r.status, r.headers.get("X-Bidder-Reload")
        except urllib.error.HTTPError as e:
            status, reload_hdr = e.code, None
        if status != 204:
            return Result("SSP-10", CONFIG, f"DELETE /token вернул HTTP {status}, ожидался 204")
        t0 = time.monotonic()

        rejected_at = {}   # (replica, token_kind) -> секунды после ответа на DELETE
        pending = {(b, kind) for b in bidders for kind in tokens}
        errors = set()
        while pending and time.monotonic() - t0 < observe_s:
            for b, kind in sorted(pending):
                outcome = probe(b, key, tokens[kind], run_id)
                if outcome == "rejected":
                    rejected_at[(b, kind)] = time.monotonic() - t0
                elif outcome.startswith("error"):
                    errors.add((b, kind, outcome))
            pending -= set(rejected_at)
            if pending:
                time.sleep(POLL_S)

        evidence = {
            "deadline_s": REVOKE_DEADLINE_S,
            "x_bidder_reload": reload_hdr,
            "seconds_to_reject": {f"{b} {kind}": round(rejected_at[(b, kind)], 3) if (b, kind) in rejected_at else None
                                  for b in bidders for kind in tokens},
        }
        if errors:
            return Result("SSP-10", CONFIG, f"реплика ответила не 2xx/403/404: {sorted(errors)}", evidence)
        slow = {k: v for k, v in evidence["seconds_to_reject"].items() if v is None or v > REVOKE_DEADLINE_S}
        if slow:
            return Result("SSP-10", FAIL,
                          f"отозванный токен принимается дольше {REVOKE_DEADLINE_S} с: {slow} (None = не отвергнут за {observe_s:.0f} с)",
                          evidence)
        return Result("SSP-10", PASS,
                      f"все {len(bidders)} реплик отвергли текущий и предыдущий токен <= {REVOKE_DEADLINE_S} с после DELETE "
                      f"(макс {max(evidence['seconds_to_reject'].values()):.3f} с)", evidence)
    finally:
        try:
            api.call("DELETE", f"/supply-partners/{pid}", ok=(200, 204, 404))
        except SystemExit:
            pass


def guard(a):
    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        return "задайте CENTRALDSP_TEST_MODE=1 (подтверждение, что цель — изолированный стенд)"
    for u in [a.api_url, *a.bidder]:
        if (urlsplit(u).hostname or "") not in LOOPBACK:
            return f"адрес {u!r} не loopback: проверка создаёт и удаляет партнёра, только локальный стенд"
    if len(set(a.bidder)) < 2:
        return "нужно минимум две разные реплики bidder (--bidder повторяется)"
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--api-url", required=True)
    p.add_argument("--bidder", action="append", default=[], help="адрес реплики bidder; повторите для каждой")
    p.add_argument("--run-id", required=True)
    p.add_argument("--admin-email")
    p.add_argument("--admin-password")
    p.add_argument("--json-out")
    a = p.parse_args(argv)
    problem = guard(a)
    if problem:
        print(f"guard: {problem}", file=sys.stderr)
        return EXIT_CODES[CONFIG]

    api = Api(a.api_url)
    if a.admin_email:
        api.call("POST", "/auth/login", {"email": a.admin_email, "password": a.admin_password})
    else:
        email = f"stand-revoke-{a.run_id}@stand.centraldsp.dev"
        api.call("POST", "/auth/register", {"email": email, "password": PW, "name": f"stand revoke {a.run_id}"})
        api.call("POST", "/auth/login", {"email": email, "password": PW})
    me = api.call("GET", "/auth/me")
    if me.get("role") not in ("admin", "superadmin"):
        print(f"нужен admin/superadmin, получено {me.get('role')!r}: задайте --admin-email", file=sys.stderr)
        return EXIT_CODES[CONFIG]

    res = measure(api, [b.rstrip("/") for b in a.bidder], a.run_id)
    print(f"{res.id} {res.status}: {res.detail}")
    for k, v in res.evidence.get("seconds_to_reject", {}).items():
        print(f"  {k}: {v}")
    if a.json_out:
        dump([res], a.json_out, {"run_id": a.run_id, "stand": "локальный стенд", "verdict": res.status,
                                 "replicas": len(a.bidder)})
    return EXIT_CODES[res.status]


if __name__ == "__main__":
    sys.exit(main())
