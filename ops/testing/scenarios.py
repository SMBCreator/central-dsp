"""Сценарии имитатора SSP. Каждый возвращает список Result с ID из docs/audit/pre_ssp_test_audit.md.

Принцип: PASS только при доказанном критерии. Нет данных для проверки (например, 204 вместо
ставки) -> NOT TESTED, а не PASS. Все запросы идут с test=1.
"""
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from report import CONFIG, FAIL, NOT_TESTED, PASS, Result
from simclient import (TOKEN_HEADER, contract_observations, extract_urls, http, make_bid_request,
                       public_url_problem, validate_bid_response)

INTERNAL_CHECK_HEADER = "X-CentralDSP-Internal-Check"
SKIP_TOKEN_HEADER = "X-CentralDSP-Skip-Token"


@dataclass
class Ctx:
    base_url: str
    endpoint_key: str
    token: str
    run_id: str
    timeout: float = 5.0
    # Вывод ops/testing/seed_stand.py (--stand-file): партнёры B..E и ожидаемый erid.
    # Пусто = сценарии, которым нужны эти данные, дают NOT TESTED.
    stand: dict = field(default_factory=dict)

    @property
    def bid_url(self):
        return self.bid_url_for(self.endpoint_key)

    def bid_url_for(self, key):
        return f"{self.base_url.rstrip('/')}/rtb/bid/{key}"

    def partner(self, name):
        return (self.stand.get("partners") or {}).get(name)


def _post(ctx, body, token="__ctx__", key=None, extra_headers=None):
    headers = {"Content-Type": "application/json"}
    tok = ctx.token if token == "__ctx__" else token
    if tok:
        headers[TOKEN_HEADER] = tok
    headers.update(extra_headers or {})
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    return http("POST", ctx.bid_url_for(key or ctx.endpoint_key), body, headers, ctx.timeout)


def _need(ctx, rid, *names):
    """Result NOT TESTED, если в --stand-file нет нужных партнёров; иначе None."""
    missing = [n for n in names if not ctx.partner(n)]
    if missing:
        return [Result(rid, NOT_TESTED, f"нет партнёра(ов) {missing} в --stand-file (ops/testing/seed_stand.py)")]
    return None


_BID_IDS = ("RTB-01", "RTB-07", "RTB-08", "DEP-07", "RTB-09", "ORD-02")


def s_valid_bid(ctx):
    """SSP-01, RTB-01, RTB-07, RTB-08, DEP-07, RTB-09, ORD-02."""
    req = make_bid_request(ctx.run_id)
    status, body = _post(ctx, req)
    if status == 0:
        return [Result(i, CONFIG, "хост недоступен") for i in ("SSP-01",) + _BID_IDS]
    if status in (401, 403, 404):
        d = f"HTTP {status}: неверные токен/endpoint_key или IP не в allowlist"
        return [Result(i, CONFIG, d) for i in ("SSP-01",) + _BID_IDS]
    if status >= 500:
        d = f"HTTP {status} от биддера"
        return [Result(i, FAIL, d) for i in ("SSP-01",) + _BID_IDS]
    out = [Result("SSP-01", PASS if status in (200, 204) else FAIL, f"HTTP {status}")]
    if status == 204:
        d = "204 no-bid: нет тестовой кампании под этот запрос (RUB, banner 300x250, гео RUS) - проверка ставки не выполнена"
        return out + [Result(i, NOT_TESTED, d) for i in _BID_IDS]
    if status != 200:
        return out + [Result(i, FAIL, f"неожиданный HTTP {status}") for i in _BID_IDS]
    reason = validate_bid_response(req, body)
    ev = {"request_id": req["id"]}
    if reason:
        d = f"невалидный BidResponse: {reason}"
        return out + [Result(i, FAIL, d, ev) for i in ("RTB-01", "RTB-07", "RTB-08")] + [
            Result(i, NOT_TESTED, "ответ невалиден", ev) for i in ("DEP-07", "RTB-09", "ORD-02")]
    resp = json.loads(body)
    out += [Result("RTB-01", PASS, "200 и валидный BidResponse", ev),
            Result("RTB-07", PASS, "id и impid совпадают с запросом", ev),
            Result("RTB-08", PASS, "цена конечная, положительная, не ниже floor, валюта допустима", ev)]
    out.append(_contract_result(resp, ev))
    out.append(_erid_result(ctx, resp, ev))
    urls = extract_urls(resp)
    problems = [f"{u[:80]} -> {p}" for u in urls if (p := public_url_problem(u))]
    ev["urls_checked"] = len(urls)
    if not urls:
        out.append(Result("DEP-07", NOT_TESTED, "в ответе нет URL для проверки", ev))
    elif problems:
        out.append(Result("DEP-07", FAIL, "; ".join(problems[:5]), ev))
    else:
        out.append(Result("DEP-07", PASS, f"все {len(urls)} URL публичные https", ev))
    return out


def s_auth(ctx):
    """SSP-02: без токена и с неверным токеном ставок быть не должно."""
    s1, _ = _post(ctx, make_bid_request(ctx.run_id), token="")
    s2, _ = _post(ctx, make_bid_request(ctx.run_id), token="wrong-token-" + ctx.run_id)
    if 0 in (s1, s2):
        return [Result("SSP-02", CONFIG, "хост недоступен")]
    ev = {"no_token": s1, "wrong_token": s2}
    if all(s in (401, 403) for s in (s1, s2)):
        return [Result("SSP-02", PASS, "оба запроса отклонены (401/403)", ev)]
    return [Result("SSP-02", FAIL, f"ожидалось 401/403, получено без токена={s1}, неверный={s2}", ev)]


def s_malformed(ctx):
    """RTB-03, RTB-04: мусорные запросы не должны давать 5xx и ставку."""
    cases3 = {"broken_json": b"{bad json", "empty_body": b"", "wrong_types": b'{"id":1,"imp":"x"}'}
    cases4 = {"no_imp": {"id": "x1", "test": 1}, "empty_imp": {"id": "x2", "test": 1, "imp": []}}
    out = []
    for rid, cases in (("RTB-03", cases3), ("RTB-04", cases4)):
        got = {n: _post(ctx, b)[0] for n, b in cases.items()}
        if 0 in got.values():
            out.append(Result(rid, CONFIG, "хост недоступен", got))
            continue
        bad = {n: s for n, s in got.items() if not (400 <= s < 500 or s == 204)}
        out.append(Result(rid, FAIL if bad else PASS,
                          f"недопустимые ответы: {bad}" if bad else "все ответы 4xx/204, 5xx нет", got))
    return out


def _contract_result(resp, ev):
    """RTB-09: структурный брак = FAIL; без согласованного контракта SSP PASS не ставим."""
    errors, notes = contract_observations(resp)
    if errors:
        return Result("RTB-09", FAIL, "; ".join(errors[:5]), ev)
    d = "crid/adm есть; контракт конкретного SSP не задан"
    return Result("RTB-09", NOT_TESTED, d + (f"; замечания: {'; '.join(notes[:5])}" if notes else ""), ev)


def _erid_result(ctx, resp, ev):
    """ORD-02: erid креатива из БД (seed_stand) присутствует в фактическом ответе."""
    expected = ctx.stand.get("erid")
    if not expected:
        return Result("ORD-02", NOT_TESTED, "ожидаемый erid неизвестен (нет --stand-file)", ev)
    for sb in resp.get("seatbid", []):
        for b in sb.get("bid", []):
            if b.get("crid") != ctx.stand.get("creative_id"):
                continue
            in_ext = (b.get("ext") or {}).get("erid") == expected
            in_adm = expected in (b.get("adm") or "")
            if in_ext and in_adm:
                return Result("ORD-02", PASS, f"erid {expected} в bid.ext.erid и в adm", ev)
            return Result("ORD-02", FAIL, f"erid {expected}: ext={in_ext}, adm={in_adm}", ev)
    return Result("ORD-02", NOT_TESTED, "в ответе нет бида тестового креатива", ev)


def s_cross_partner(ctx):
    """SSP-03: токен партнёра A на endpoint партнёра B — отказ."""
    if (nt := _need(ctx, "SSP-03", "A", "B")):
        return nt
    a, b = ctx.partner("A"), ctx.partner("B")
    s, _ = _post(ctx, make_bid_request(ctx.run_id), token=a["token"], key=b["endpoint_key"])
    if s == 0:
        return [Result("SSP-03", CONFIG, "хост недоступен")]
    ok = s in (401, 403)
    return [Result("SSP-03", PASS if ok else FAIL, f"токен A на endpoint B -> HTTP {s}", {"status": s})]


def s_inactive_partner(ctx):
    """SSP-05: партнёр в статусе без права торгов (paused) не получает ставок даже с верным токеном."""
    if (nt := _need(ctx, "SSP-05", "C")):
        return nt
    c = ctx.partner("C")
    s, body = _post(ctx, make_bid_request(ctx.run_id), token=c["token"], key=c["endpoint_key"])
    if s == 0:
        return [Result("SSP-05", CONFIG, "хост недоступен")]
    ok = s in (204, 401, 403, 404)
    return [Result("SSP-05", PASS if ok else FAIL,
                   f"партнёр status={c.get('status')} -> HTTP {s}" + ("" if ok else f", тело {body[:80]!r}"), {"status": s})]


def s_internal_header(ctx):
    """SSP-07: внешний клиент с поддельным internal-check (и Skip-Token) без токена — отказ.
    С настоящим секретом снаружи заголовок должен срезать прокси; это проверяется на стенде через Caddy."""
    hdr = {INTERNAL_CHECK_HEADER: "forged-" + secrets.token_hex(16), SKIP_TOKEN_HEADER: "1"}
    s, _ = _post(ctx, make_bid_request(ctx.run_id), token="", extra_headers=hdr)
    if s == 0:
        return [Result("SSP-07", CONFIG, "хост недоступен")]
    ok = s in (401, 403)
    return [Result("SSP-07", PASS if ok else FAIL, f"поддельный internal-check + Skip-Token без токена -> HTTP {s}",
                   {"status": s})]


def s_ip_allowlist(ctx):
    """SSP-06: партнёр D с allowlist 198.51.100.7; клиент не из allowlist подделывает X-Forwarded-For.
    PASS = отказ: чужой IP отклонён, подделанный XFF не обходит (за прокси он перезаписывается)."""
    if (nt := _need(ctx, "SSP-06", "D")):
        return nt
    d = ctx.partner("D")
    allowed = (d.get("ip_whitelist") or ["198.51.100.7/32"])[0].split("/")[0]
    s_plain, _ = _post(ctx, make_bid_request(ctx.run_id), token=d["token"], key=d["endpoint_key"])
    s_spoof, _ = _post(ctx, make_bid_request(ctx.run_id), token=d["token"], key=d["endpoint_key"],
                       extra_headers={"X-Forwarded-For": allowed, "X-Real-IP": allowed})
    if 0 in (s_plain, s_spoof):
        return [Result("SSP-06", CONFIG, "хост недоступен")]
    ev = {"plain": s_plain, "spoofed_xff": s_spoof}
    ok = s_plain == 403 and s_spoof == 403
    return [Result("SSP-06", PASS if ok else FAIL, f"чужой IP -> {s_plain}, поддельный XFF={allowed} -> {s_spoof}", ev)]


def s_no_match(ctx):
    """RTB-02: валидный запрос, под который нет кампании (размер 7x7) -> 204 без тела."""
    req = make_bid_request(ctx.run_id)
    req["imp"][0]["banner"] = {"w": 7, "h": 7, "format": [{"w": 7, "h": 7}]}
    s, body = _post(ctx, req)
    if s == 0:
        return [Result("RTB-02", CONFIG, "хост недоступен")]
    if s in (401, 403, 404):
        return [Result("RTB-02", CONFIG, f"HTTP {s}: токен/endpoint")]
    ok = s == 204 and not body
    return [Result("RTB-02", PASS if ok else FAIL, f"HTTP {s}, тело {len(body)} байт", {"status": s})]


def s_qps(ctx):
    """SSP-08 (малый всплеск, не нагрузка): партнёр E qps_limit=3 получает 429, A в тот же момент — нет;
    через 2 с E снова принимается. 15 запросов к E и 5 к A."""
    if (nt := _need(ctx, "SSP-08", "A", "E")):
        return nt
    a, e = ctx.partner("A"), ctx.partner("E")
    limit = int(e.get("qps_limit") or 3)
    jobs = [(e, i) for i in range(limit * 5)] + [(a, i) for i in range(5)]
    with ThreadPoolExecutor(max_workers=10) as pool:
        got = list(pool.map(lambda j: (j[0]["endpoint_key"],
                                       _post(ctx, make_bid_request(ctx.run_id), token=j[0]["token"],
                                             key=j[0]["endpoint_key"])[0]), jobs))
    e_codes = [s for k, s in got if k == e["endpoint_key"]]
    a_codes = [s for k, s in got if k == a["endpoint_key"]]
    if 0 in e_codes + a_codes:
        return [Result("SSP-08", CONFIG, "хост недоступен")]
    time.sleep(2.1)
    after, _ = _post(ctx, make_bid_request(ctx.run_id), token=e["token"], key=e["endpoint_key"])
    ev = {"E": sorted(set(e_codes)), "E_429": e_codes.count(429), "A": sorted(set(a_codes)), "E_after_2s": after}
    ok = e_codes.count(429) > 0 and 429 not in a_codes and after in (200, 204)
    return [Result("SSP-08", PASS if ok else FAIL,
                   f"E: 429×{e_codes.count(429)} из {len(e_codes)}, A без 429: {429 not in a_codes}, E через 2 с -> {after}",
                   ev)]


SCENARIOS = [s_valid_bid, s_auth, s_malformed, s_cross_partner, s_inactive_partner, s_internal_header,
             s_ip_allowlist, s_no_match, s_qps]
# SSP-09 выдаёт run_suite.scan_for_secrets (нужны файлы логов), остальные — сценарии выше.
IMPLEMENTED_IDS = {"SSP-01", "SSP-02", "SSP-03", "SSP-05", "SSP-06", "SSP-07", "SSP-08", "SSP-09",
                   "RTB-01", "RTB-02", "RTB-03", "RTB-04", "RTB-07", "RTB-08", "RTB-09", "DEP-07", "ORD-02"}
