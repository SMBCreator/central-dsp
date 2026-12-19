#!/usr/bin/env python3
"""Задача 3 плана аудита: ПРОДАКШН Caddyfile на настоящем Caddy в стеке Actions.

Три пункта плана (docs/audit/pre_ssp_test_audit.md), закрывающие дыры безопасности:

  EVT-01  ссылки BidResponse работают через Caddy (сам прогон: stand_events.py --only evt01,
          здесь только негативный контроль: чужой Host отвечает пустым 200 и не должен
          сойти за «ссылка отработала»);
  SSP-07  внутренний заголовок X-CentralDSP-Internal-Check (+ Skip-Token) снаружи срезан Caddy:
          запрос клиента с настоящим RTB_API_TOKEN не получает внутренних прав;
  SSP-09  токены партнёров (и RTB_API_TOKEN) не попадают в access-лог Caddy: заголовки,
          legacy-заголовок, Authorization, Cookie, query, путь.

Стенд поднимает три Caddy (ops/tests/compose.ci-stand.yml):
  caddy              боевой Caddyfile без изменений (:18080);
  caddy-ctl-nostrip  тот же файл БЕЗ двух правил `request_header -X-CentralDSP-*` (:18081);
  caddy-ctl-nolog    тот же файл с access-логом `format json` без маскирования (:18082).
Контрольные файлы собирает этот же скрипт (--make-controls) из боевого Caddyfile, а не
хранятся руками: они не разойдутся с боевым. Контроль обязан «упасть» (обход работает,
токен виден в логе) — иначе проверка слепая и результат FAIL.

    CENTRALDSP_TEST_MODE=1 python ops/testing/stand_caddy.py --make-controls ops/tests/caddy-generated
    CENTRALDSP_TEST_MODE=1 python ops/testing/stand_caddy.py --stand-file stand.json \\
        --internal-token "$RTB_API_TOKEN" --json-out report.json

Журналы берутся `docker compose logs` (нужен COMPOSE_FILE/COMPOSE_PROJECT_NAME стенда).
Токены в отчёт и вывод не попадают: только имена векторов и счётчики.
Exit: как run_suite.py (0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED).
"""
import argparse
import secrets as token_gen
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from simclient import TOKEN_HEADER, make_bid_request  # noqa: E402

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
INTERNAL_CHECK = "X-CentralDSP-Internal-Check"
SKIP_TOKEN = "X-CentralDSP-Skip-Token"
LEGACY_TOKEN = "X-SSP-Token"
VECTOR_HEADER = "X-Stand-Vector"      # метка вектора: попадает в лог, сам не секрет
STRIP_RULE = re.compile(r"^[ \t]*request_header[ \t]+-X-CentralDSP-(Internal-Check|Skip-Token)[ \t]*$", re.M)
NOTE = "стенд Actions: Caddy по HTTP на loopback, Host=ci-stand.local, TLS/ACME/HTTP3 не проверялись"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(method, url, body=None, headers=None, timeout=10.0):
    """(status, body, headers); status 0 = сеть."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b"", {}


# --- контрольные Caddyfile из боевого -------------------------------------------------

def _block_end(text, open_idx):
    depth = 0
    for j in range(open_idx, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return j
    raise ValueError("незакрытый блок")


def make_controls(prod):
    """(без срезания заголовков, без маскирования лога). Падает, если боевой файл изменился так,
    что правка не применилась: контроль не должен молча совпасть с боевым Caddyfile."""
    nostrip, n = STRIP_RULE.subn("", prod)
    if n != 2:
        raise ValueError(f"ожидались ровно 2 правила request_header -X-CentralDSP-*, найдено {n}")
    m = re.search(r"^[ \t]*format[ \t]+filter[ \t]*\{", prod, re.M)
    if not m:
        raise ValueError("в боевом Caddyfile нет `format filter {`")
    end = _block_end(prod, m.end() - 1)
    nolog = prod[:m.start()] + "\t\tformat json" + prod[end + 1:]
    if nolog == prod or "format filter" in nolog:
        raise ValueError("контроль без маскирования лога не отличается от боевого")
    return nostrip, nolog


# --- детектор токенов в логе -----------------------------------------------------------

def leak_counts(log_text, secrets):
    """{вектор: {имя секрета: число строк с ним}} по строкам access-лога. Вектор берётся из заголовка
    X-Stand-Vector самой строки (JSON), у нераспознанных строк — "?". Значения секретов не возвращаются."""
    out = {}
    for line in log_text.splitlines():
        hit = [name for name, val in secrets.items() if val and val in line]
        if not hit:
            continue
        vec = "?"
        try:
            hdrs = json.loads(line).get("request", {}).get("headers", {})
            vec = (hdrs.get(VECTOR_HEADER) or ["?"])[0]
        except (ValueError, AttributeError):
            pass
        for name in hit:
            out.setdefault(vec, {}).setdefault(name, 0)
            out[vec][name] += 1
    return out


def compose_logs(service):
    p = subprocess.run(["docker", "compose", "logs", "--no-color", "--no-log-prefix", service],
                       capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


# --- запросы ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, a, stand):
        self.a = a
        self.stand = stand
        self.run_id = a.run_id

    def partner(self, name):
        return self.stand["partners"][name]

    def bid(self, base, key, headers=None, query="", suffix="", vector="plain"):
        h = {"Content-Type": "application/json", "Host": self.a.proxy_host, VECTOR_HEADER: vector}
        h.update(headers or {})
        body = json.dumps(make_bid_request(self.run_id)).encode()
        s, resp, rh = http("POST", f"{base}/rtb/bid/{key}{suffix}{query}", body, h)
        return s, resp, rh


# --- SSP-07 ----------------------------------------------------------------------------

def ssp07(c):
    d = c.partner("D")                 # allowlist 198.51.100.7: клиент стенда в него не входит
    secret = c.a.internal_token
    forged = {INTERNAL_CHECK: secret, SKIP_TOKEN: "1"}
    cases = {
        "internal+skip, без токена": (forged, None),
        "internal, токен партнёра, чужой IP": ({INTERNAL_CHECK: secret}, d["token"]),
        "базовая линия: токен партнёра, чужой IP": ({}, d["token"]),
    }
    res, evid = {}, {}
    for label, (hdr, tok) in cases.items():
        h = dict(hdr)
        if tok:
            h[TOKEN_HEADER] = tok
        sp, _, _ = c.bid(c.a.proxy, d["endpoint_key"], h, vector="ssp07")
        sc, _, _ = c.bid(c.a.ctl_nostrip, d["endpoint_key"], h, vector="ssp07")
        res[label] = (sp, sc)
        evid[label] = {"caddy": sp, "ctl_nostrip": sc}
    out = []
    prod_bad = {k: v[0] for k, v in res.items() if v[0] not in (401, 403)}
    out.append(Result("SSP-07:caddy", PASS if not prod_bad else FAIL,
                      f"{NOTE}. Через боевой Caddyfile внутренний заголовок снаружи "
                      + ("не даёт доступа (все варианты 401/403)" if not prod_bad
                         else f"ОБХОДИТ защиту: {prod_bad}"), evid))
    # Контроль: без правил обход обязан работать (200/204) во всех вариантах с заголовком,
    # а базовая линия остаётся 403 — иначе различие не от заголовка.
    ctl_bypass = {k: v[1] for k, v in res.items() if k.startswith("internal") and v[1] in (200, 204)}
    ctl_ok = len(ctl_bypass) == 2 and res["базовая линия: токен партнёра, чужой IP"][1] in (401, 403)
    out.append(Result("SSP-07:caddy:control", PASS if ctl_ok else FAIL,
                      "контроль (Caddyfile без правил срезания): заголовок доходит до биддера и открывает доступ — "
                      "проверка умеет падать" if ctl_ok else
                      f"контроль слепой: без правил обход не воспроизвёлся, ответы {evid}", evid))
    return out


# --- SSP-09 ----------------------------------------------------------------------------

def ssp09_vectors(c):
    """Все способы, которыми токен партнёра или внутренний секрет может оказаться в запросе к Caddy.
    Принимает биддер только два заголовка (partner_auth.go); остальное — места, куда токен попадает
    ошибкой SSP (query, путь) или клиентской библиотеки (Authorization, Cookie): лог пишет их все."""
    a = c.partner("A")
    t, key, secret = a["token"], a["endpoint_key"], c.a.internal_token
    return [
        ("header X-CentralDSP-Token", dict(headers={TOKEN_HEADER: t})),
        ("header X-SSP-Token (legacy)", dict(headers={LEGACY_TOKEN: t})),
        ("header Authorization Bearer", dict(headers={"Authorization": f"Bearer {t}", TOKEN_HEADER: t})),
        ("header Cookie", dict(headers={"Cookie": f"ssp_token={t}", TOKEN_HEADER: t})),
        ("query token=", dict(headers={TOKEN_HEADER: t}, query=f"?token={t}")),
        ("query ssp_token/access_token/api_key", dict(headers={TOKEN_HEADER: t},
                                                       query=f"?ssp_token={t}&access_token={t}&api_key={t}")),
        ("path /rtb/bid/{key}/{token}", dict(headers={}, suffix=f"/{t}")),
        ("path /rtb/bid/{token}", dict(headers={}, key=t)),
        ("header X-CentralDSP-Internal-Check", dict(headers={INTERNAL_CHECK: secret, SKIP_TOKEN: "1"})),
        ("query internal_token=", dict(headers={TOKEN_HEADER: t}, query=f"?internal_token={secret}")),
    ], key


SHARE_VECTORS = ("path /api/share/public/{token}", "path /share/{token}")


def share_request(c, base, vector, token):
    """F-13: токен публичной ссылки отчёта лежит в ПУТИ (GET без авторизации), а не в /rtb/bid."""
    path = "/api/share/public/" if vector == SHARE_VECTORS[0] else "/share/"
    h = {"Host": c.a.proxy_host, VECTOR_HEADER: vector}
    s, _, _ = http("GET", f"{base}{path}{token}?hours=24", None, h)
    return s


def ssp09(c):
    vectors, key = ssp09_vectors(c)
    share_token = token_gen.token_urlsafe(24)
    secrets = {"partner-token": c.partner("A")["token"], "rtb-api-token": c.a.internal_token,
               "share-token": share_token}
    statuses = {}
    for name, kw in vectors:
        for base in (c.a.proxy, c.a.ctl_nolog):
            s, _, _ = c.bid(base, kw.get("key", key), kw.get("headers"), kw.get("query", ""), kw.get("suffix", ""),
                            vector=name)
            statuses.setdefault(name, []).append(s)
    for name in SHARE_VECTORS:
        for base in (c.a.proxy, c.a.ctl_nolog):
            statuses.setdefault(name, []).append(share_request(c, base, name, share_token))
    n_vec = len(vectors) + len(SHARE_VECTORS)
    time.sleep(2)                        # журналы Caddy -> docker
    out = []
    logs = {}
    for svc in ("caddy", "caddy-ctl-nolog"):
        rc, text = compose_logs(svc)
        if rc != 0 or not text:
            return [Result("SSP-09:caddy", NOT_TESTED, f"docker compose logs {svc} не отдал журнал (код {rc})")]
        logs[svc] = text
    access = {s: [ln for ln in t.splitlines() if '"http.log.access' in ln] for s, t in logs.items()}
    n_prod, n_ctl = len(access["caddy"]), len(access["caddy-ctl-nolog"])
    if n_prod < n_vec or n_ctl < n_vec:
        return [Result("SSP-09:caddy", NOT_TESTED,
                       f"в access-логе мало строк (caddy={n_prod}, ctl={n_ctl}, ожидалось >= {n_vec}): "
                       "формат лога не распознан, проверка не доказывает отсутствие утечки")]
    prod = leak_counts("\n".join(access["caddy"]), secrets)
    ctl = leak_counts("\n".join(access["caddy-ctl-nolog"]), secrets)
    detail_prod = {v: sorted(n) for v, n in prod.items()}
    out.append(Result("SSP-09:caddy", PASS if not prod else FAIL,
                      f"{NOTE}. Access-лог боевого Caddyfile ({n_prod} строк, векторов {n_vec}): "
                      + ("секретов нет" if not prod else f"секреты в логе по векторам: {detail_prod}"),
                      {"leaks": detail_prod, "access_lines": n_prod, "statuses": statuses}))
    ctl_vecs = {v for v, n in ctl.items() if "partner-token" in n}
    expect = {"header X-CentralDSP-Token", "header X-SSP-Token (legacy)"}
    ctl_ok = expect <= ctl_vecs and "rtb-api-token" in {k for n in ctl.values() for k in n}
    ctl_ok = ctl_ok and set(SHARE_VECTORS) <= {v for v, n in ctl.items() if "share-token" in n}
    out.append(Result("SSP-09:caddy:control", PASS if ctl_ok else FAIL,
                      "контроль (лог без маскирования): токен виден в заголовках, детектор его находит" if ctl_ok else
                      f"контроль слепой: без маскирования токен не найден в {sorted(expect - ctl_vecs)}",
                      {"leaks": {v: sorted(n) for v, n in ctl.items()}}))
    mixed = leak_counts(access["caddy"][0] + "\n" + json.dumps(
        {"logger": "http.log.access", "request": {"headers": {VECTOR_HEADER: ["mixed"]}},
         "note": secrets["partner-token"]}), secrets)
    out.append(Result("SSP-09:detector:control", PASS if "mixed" in mixed else FAIL,
                      "детектор находит подмешанный в чистый лог токен" if "mixed" in mixed
                      else "детектор не нашёл подмешанный токен"))
    return out


# --- EVT-01: контроль ------------------------------------------------------------------

def evt01_control(c):
    a = c.partner("A")
    s, body, _ = c.bid(c.a.proxy, a["endpoint_key"], {TOKEN_HEADER: a["token"]}, vector="evt01")
    if s != 200:
        return [Result("EVT-01:caddy:control", NOT_TESTED, f"ставка через Caddy не получена: HTTP {s}")]
    nurl = json.loads(body)["seatbid"][0]["bid"][0]["nurl"].replace("${AUCTION_PRICE}", "30")
    parts = urlsplit(nurl)
    path_q = parts.path + ("?" + parts.query if parts.query else "")

    def looks_alive(host):
        st, b, h = http("GET", c.a.proxy + path_q, headers={"Host": host})
        return st == 200 and (h.get("Content-Type") or "").split(";")[0] == "application/json"

    wrong = looks_alive("wrong-host.invalid")
    return [Result("EVT-01:caddy:control", PASS if not wrong else FAIL,
                   "контроль: на чужой Host Caddy не отдаёт JSON, проверка Content-Type отличает пустой 200 от ответа backend"
                   if not wrong else "контроль слепой: на чужой Host пришёл application/json")]


# --- main ------------------------------------------------------------------------------

def guard(a):
    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        return "нужен CENTRALDSP_TEST_MODE=1"
    for u in (a.proxy, a.ctl_nostrip, a.ctl_nolog):
        if (urlsplit(u).hostname or "") not in LOOPBACK:
            return f"адрес не loopback: {urlsplit(u).hostname}"
    if not os.environ.get("COMPOSE_PROJECT_NAME", "").startswith("centraldsp-ci-stand-"):
        return "COMPOSE_PROJECT_NAME должен начинаться с centraldsp-ci-stand-"
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--make-controls", metavar="DIR", help="записать контрольные Caddyfile из ./Caddyfile и выйти")
    p.add_argument("--caddyfile", default="Caddyfile")
    p.add_argument("--stand-file")
    p.add_argument("--proxy", default="http://127.0.0.1:18080")
    p.add_argument("--ctl-nostrip", default="http://127.0.0.1:18081")
    p.add_argument("--ctl-nolog", default="http://127.0.0.1:18082")
    p.add_argument("--proxy-host", default="ci-stand.local")
    p.add_argument("--internal-token", default=os.environ.get("RTB_API_TOKEN", ""))
    p.add_argument("--run-id", default="caddy")
    p.add_argument("--json-out")
    a = p.parse_args(argv)
    if a.make_controls:
        nostrip, nolog = make_controls(Path(a.caddyfile).read_text())
        d = Path(a.make_controls)
        d.mkdir(parents=True, exist_ok=True)
        (d / "Caddyfile.nostrip").write_text(nostrip)
        (d / "Caddyfile.nolog").write_text(nolog)
        print(f"контрольные Caddyfile записаны в {d}")
        return 0
    if not a.stand_file or len(a.internal_token) < 16:
        print("нужны --stand-file и --internal-token (RTB_API_TOKEN стенда)", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    if (why := guard(a)):
        print(f"guard: {why}", file=sys.stderr)
        return EXIT_CODES[CONFIG]
    c = Ctx(a, json.load(open(a.stand_file)))
    results = []
    for fn in (ssp07, evt01_control, ssp09):
        results.extend(fn(c))
    for r in results:
        print(f"  {r.status:<10} {r.id:<24} {r.detail[:1500]}")
    verdict = overall(results)
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "verdict": verdict, "note": NOTE})
    print(f"ИТОГ: {verdict}")
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
