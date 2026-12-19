#!/usr/bin/env python3
"""ACC-09 (ops): секреты не раскрываются в метриках, ошибках и диагностике.

Критерий плана (docs/audit/pre_ssp_test_audit.md): «Секреты в метриках, ошибках, диагностике» ->
«Не раскрываются». Скрипт собирает ответы поверхностей и ищет в них секреты стенда:

  - метрики: backend /metrics, /health, /ready, bidder (все реплики) /metrics, /healthz;
  - ошибки: 401/403/404/405/422 и некорректные тела backend, плохой токен и мусорные тела bidder;
  - диагностика: /campaigns/{id}/diagnostics|blocks|shading, /ml/status, /auth/me, /supply-partners;
  - журналы контейнеров стенда (--logs-file): после всех провоцирующих запросов.

Что считается секретом: ЗНАЧЕНИЯ секретов стенда (SESSION_SECRET, EVENT_TOKEN_SECRET, RTB_API_TOKEN,
CRON_SECRET, POSTGRES_PASSWORD из окружения, пароль админа, токены партнёров из stand.json, значение
cookie сессии) и шаблоны: DSN с паролем, приватный ключ PEM, Bearer-токен, JSON-поля с именами
password/secret/api_key/private_key. Значения секретов нигде не печатаются: в отчёте только имя секрета
и поверхность. Контроль детектора: подмешанный в тестовую строку известный секрет обязан быть найден.

Ограничения: стенд Actions, loopback; админ вместо менеджера; поверхности только перечисленные выше.
Продакшен-метрики, Prometheus/Alertmanager и логи вне контейнеров стенда не проверяются.

    python ops/testing/stand_secrets.py --api-url http://127.0.0.1:18000 \\
        --bidder http://127.0.0.1:18090 --bidder http://127.0.0.1:18091 \\
        --admin-email ... --admin-password ... --stand-file /tmp/stand-private/stand.json \\
        --logs-file /tmp/stand-private/compose.log --json-out /tmp/report-acc09.json

Exit: 0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED (как run_suite.py).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
ENV_SECRETS = ("SESSION_SECRET", "EVENT_TOKEN_SECRET", "RTB_API_TOKEN", "CRON_SECRET", "POSTGRES_PASSWORD")
PATTERNS = {
    "dsn_with_password": re.compile(r"(postgres(ql)?|redis|amqp)://[^\s\"'/:@]*:[^\s\"'@]{3,}@", re.I),
    "private_key_pem": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "bearer_token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
}
SECRET_KEY_RE = re.compile(r"(^|_)(password|passwd|secret|api_?key|private_?key|hashed_?password|password_?hash)($|_)", re.I)


def request(method, url, body=None, headers=None, cookie=""):
    """(status, body_text, headers_text без Set-Cookie). status 0 = сеть недоступна."""
    h = dict(headers or {})
    if cookie:
        h["Cookie"] = cookie
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, raw, hdrs = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, raw, hdrs = e.code, e.read(), e.headers
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, "", ""
    head = "\n".join(f"{k}: {v}" for k, v in hdrs.items() if k.lower() != "set-cookie")
    return status, raw.decode("utf-8", "replace"), head


def json_secret_keys(text):
    """Имена JSON-полей вида password/secret/api_key с непустым строковым значением."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and len(v) >= 6 and SECRET_KEY_RE.search(str(k)):
                    found.append(".".join(path + [str(k)]))
                walk(v, path + [str(k)])
        elif isinstance(node, list):
            for i, v in enumerate(node[:200]):
                walk(v, path + [str(i)])

    walk(data, [])
    return found


def scan(text, secrets, with_json_keys=True):
    """Список находок (имя секрета или шаблона). Значения не возвращаются."""
    hits = [name for name, value in secrets.items() if value and value in text]
    hits += [name for name, rx in PATTERNS.items() if rx.search(text)]
    if with_json_keys:
        hits += [f"json_key:{k}" for k in json_secret_keys(text)]
    return sorted(set(hits))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-url", required=True)
    ap.add_argument("--bidder", action="append", required=True)
    ap.add_argument("--admin-email", required=True)
    ap.add_argument("--admin-password", required=True)
    ap.add_argument("--stand-file", required=True)
    ap.add_argument("--logs-file", action="append", default=[])
    ap.add_argument("--compose-logs", action="store_true", help="снять журналы backend/bidder-go/scheduler через docker compose logs после проб")
    ap.add_argument("--json-out", required=True)
    a = ap.parse_args()

    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        print("CONFIG: нужен CENTRALDSP_TEST_MODE=1 (изолированный стенд)")
        return EXIT_CODES[CONFIG]
    for u in [a.api_url, *a.bidder]:
        if urlsplit(u).hostname not in LOOPBACK:
            print(f"CONFIG: только loopback-адреса, получено {u}")
            return EXIT_CODES[CONFIG]

    api = a.api_url.rstrip("/")
    stand = json.loads(Path(a.stand_file).read_text(encoding="utf-8"))
    secrets = {name: os.environ.get(name, "") for name in ENV_SECRETS}
    secrets["admin_password"] = a.admin_password
    for label, p in stand.get("partners", {}).items():
        secrets[f"partner_{label}_token"] = p.get("token", "")
    secrets = {k: v for k, v in secrets.items() if v and len(v) >= 8}
    missing = [n for n in ENV_SECRETS if len(os.environ.get(n, "")) < 8]
    if missing:
        print(f"CONFIG: не заданы секреты стенда в окружении: {missing}")
        return EXIT_CODES[CONFIG]

    results = []

    # Контроль детектора: известный секрет и шаблоны обязаны находиться в подмешанной строке.
    probe = f"x {secrets['SESSION_SECRET']} y postgresql://u:pw12345@db:5432/x Bearer {'A' * 24}"
    control = scan(probe, secrets) + scan('{"password": "abcdefgh"}', secrets)
    ok = {"SESSION_SECRET", "dsn_with_password", "bearer_token", "json_key:password"} <= set(control)
    results.append(Result("ACC-09:detector-control", PASS if ok else FAIL,
                          "детектор нашёл подмешанные секрет, DSN, Bearer и JSON-поле password" if ok
                          else f"детектор пропустил подмешанное, найдено {control}"))

    # Вход админа: cookie сессии тоже секрет.
    cookie, st = "", 0
    req = urllib.request.Request(api + "/auth/login", data=json.dumps({"email": a.admin_email, "password": a.admin_password}).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "Origin": api})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            st = r.status
            for v in r.headers.get_all("Set-Cookie") or []:
                if v.startswith("cdsp_session="):
                    cookie = v.split(";", 1)[0]
    except urllib.error.HTTPError as e:
        st = e.code
    if not cookie:
        print(f"CONFIG: вход админа не удался (HTTP {st})")
        return EXIT_CODES[CONFIG]
    secrets["session_cookie"] = cookie.split("=", 1)[1]
    jh = {"Content-Type": "application/json", "Origin": api}
    cid = stand["campaign_id"]
    partner = next(iter(stand["partners"].values()))

    def collect(name, probes):
        findings, codes = [], {}
        for label, (method, url, body, headers, use_cookie) in probes.items():
            st, text, head = request(method, url, body, headers, cookie if use_cookie else "")
            codes[label] = st
            if st == 0:
                findings.append(f"{label}: нет ответа")
                continue
            for hit in scan(text + "\n" + head, secrets):
                findings.append(f"{label}: {hit}")
        return findings, codes

    # Метрики и состояние.
    probes = {"backend /metrics": ("GET", api + "/metrics", None, None, False),
              "backend /health": ("GET", api + "/health", None, None, False),
              "backend /ready": ("GET", api + "/ready", None, None, False)}
    for i, b in enumerate(a.bidder):
        b = b.rstrip("/")
        probes[f"bidder{i} /metrics"] = ("GET", b + "/metrics", None, None, False)
        probes[f"bidder{i} /healthz"] = ("GET", b + "/healthz", None, None, False)
    findings, codes = collect("metrics", probes)
    bad = [f for f in findings if "нет ответа" in f] + [f for f in findings if "нет ответа" not in f]
    results.append(Result("ACC-09:metrics", FAIL if bad else PASS,
                          ("находки: " + "; ".join(bad)) if bad else f"секретов нет в {len(probes)} ответах метрик и состояния",
                          {"codes": codes}))

    # Ошибки: чужие и некорректные запросы.
    bad_bid_tokens = {"X-CentralDSP-Token": "wrong-token-" + "z" * 16}
    err = {"backend 404": ("GET", api + "/no-such-route", None, None, False),
           "backend 401": ("GET", api + "/campaigns", None, None, False),
           "backend 405": ("PUT", api + "/health", b"{}", jh, False),
           "backend login bad creds": ("POST", api + "/auth/login", json.dumps({"email": "nobody@stand.centraldsp.dev", "password": "wrong-pass-1"}).encode(), jh, False),
           "backend login malformed json": ("POST", api + "/auth/login", b"{not json", jh, False),
           "backend login wrong types": ("POST", api + "/auth/login", json.dumps({"email": 1, "password": {"a": 1}}).encode(), jh, False),
           "backend bad uuid": ("GET", api + "/campaigns/not-a-uuid", None, None, True),
           "backend bad uuid creative": ("GET", api + "/creatives/not-a-uuid", None, None, True),
           "backend empty create": ("POST", api + "/creatives", b"{}", jh, True),
           "backend sql-like id": ("GET", api + "/campaigns/%27%3B%20DROP%20TABLE%20users%3B--", None, None, True),
           "backend traversal": ("GET", api + "/uploads/..%2f..%2fetc%2fpasswd", None, None, False)}
    for i, b in enumerate(a.bidder):
        b = b.rstrip("/")
        key = partner["endpoint_key"]
        err[f"bidder{i} bad token"] = ("POST", f"{b}/rtb/bid/{key}", b'{"id":"x","imp":[]}', {**bad_bid_tokens, "Content-Type": "application/json"}, False)
        err[f"bidder{i} malformed body"] = ("POST", f"{b}/rtb/bid/{key}", b"{not json", {"X-CentralDSP-Token": partner["token"], "Content-Type": "application/json"}, False)
        err[f"bidder{i} unknown key"] = ("POST", f"{b}/rtb/bid/no-such-key", b"{}", {"Content-Type": "application/json"}, False)
        err[f"bidder{i} 404"] = ("GET", f"{b}/no-such-route", None, None, False)
    findings, codes = collect("errors", err)
    results.append(Result("ACC-09:errors", FAIL if findings else PASS,
                          ("находки: " + "; ".join(findings)) if findings else f"секретов нет в {len(err)} ответах об ошибках",
                          {"codes": codes}))

    # Диагностика кабинета (под админом).
    diag = {f"campaign {s}": ("GET", f"{api}/campaigns/{cid}/{s}", None, None, True) for s in ("diagnostics", "blocks", "shading")}
    diag["ml status"] = ("GET", api + "/campaigns/ml/status", None, None, True)
    diag["auth me"] = ("GET", api + "/auth/me", None, None, True)
    diag["supply partners"] = ("GET", api + "/supply-partners", None, None, True)
    diag["campaign"] = ("GET", f"{api}/campaigns/{cid}", None, None, True)
    findings, codes = collect("diagnostics", diag)
    unreachable = [k for k, v in codes.items() if v not in (200, 404)]
    results.append(Result("ACC-09:diagnostics", FAIL if findings else PASS,
                          ("находки: " + "; ".join(findings)) if findings else
                          f"секретов нет в {len(diag)} ответах диагностики" + (f"; не 200/404: {unreachable}" if unreachable else ""),
                          {"codes": codes}))

    # Журналы контейнеров: все запросы выше уже выполнены.
    if a.compose_logs:
        out = subprocess.run(["docker", "compose", "logs", "--no-color", "backend", "bidder-go", "scheduler"],
                             capture_output=True, text=True, timeout=120)
        if out.returncode != 0 or not out.stdout:
            results.append(Result("ACC-09:logs:compose", NOT_TESTED, f"docker compose logs не отдал журналы (код {out.returncode})"))
        else:
            hits = scan(out.stdout, secrets, with_json_keys=False)
            results.append(Result("ACC-09:logs:compose", FAIL if hits else PASS,
                                  ("находки в журнале: " + ", ".join(hits)) if hits
                                  else f"секретов нет в журналах backend, bidder-go, scheduler ({len(out.stdout)} символов, после всех проб)"))
    for lf in a.logs_file:
        p = Path(lf)
        if not p.exists():
            results.append(Result(f"ACC-09:logs:{p.name}", NOT_TESTED, "файл журнала не найден"))
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        hits = scan(text, secrets, with_json_keys=False)
        results.append(Result(f"ACC-09:logs:{p.name}", FAIL if hits else PASS,
                              ("находки в журнале: " + ", ".join(hits)) if hits else f"секретов нет в журнале ({len(text)} символов)"))

    for r in results:
        print(f"{r.status:11} {r.id}  {r.detail}")
    dump(results, a.json_out, {"task": "ACC-09", "bidders": a.bidder})
    return EXIT_CODES[overall(results)]


if __name__ == "__main__":
    sys.exit(main())
