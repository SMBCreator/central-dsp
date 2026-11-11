"""Сценарии имитатора SSP. Каждый возвращает список Result с ID из docs/audit/pre_ssp_test_audit.md.

Принцип: PASS только при доказанном критерии. Нет данных для проверки (например, 204 вместо
ставки) -> NOT TESTED, а не PASS. Все запросы идут с test=1.
"""
import json
from dataclasses import dataclass

from report import CONFIG, FAIL, NOT_TESTED, PASS, Result
from simclient import (TOKEN_HEADER, extract_urls, http, make_bid_request, public_url_problem,
                       validate_bid_response)


@dataclass
class Ctx:
    base_url: str
    endpoint_key: str
    token: str
    run_id: str
    timeout: float = 5.0

    @property
    def bid_url(self):
        return f"{self.base_url.rstrip('/')}/rtb/bid/{self.endpoint_key}"


def _post(ctx, body, token="__ctx__"):
    headers = {"Content-Type": "application/json"}
    tok = ctx.token if token == "__ctx__" else token
    if tok:
        headers[TOKEN_HEADER] = tok
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    return http("POST", ctx.bid_url, body, headers, ctx.timeout)


def s_valid_bid(ctx):
    """SSP-01, RTB-01, RTB-07, RTB-08, DEP-07."""
    req = make_bid_request(ctx.run_id)
    status, body = _post(ctx, req)
    if status == 0:
        return [Result(i, CONFIG, "хост недоступен") for i in ("SSP-01", "RTB-01", "RTB-07", "RTB-08", "DEP-07")]
    if status in (401, 403, 404):
        d = f"HTTP {status}: неверные токен/endpoint_key или IP не в allowlist"
        return [Result(i, CONFIG, d) for i in ("SSP-01", "RTB-01", "RTB-07", "RTB-08", "DEP-07")]
    if status >= 500:
        d = f"HTTP {status} от биддера"
        return [Result(i, FAIL, d) for i in ("SSP-01", "RTB-01", "RTB-07", "RTB-08", "DEP-07")]
    out = [Result("SSP-01", PASS if status in (200, 204) else FAIL, f"HTTP {status}")]
    if status == 204:
        d = "204 no-bid: нет тестовой кампании под этот запрос (RUB, banner 300x250, гео RUS) - проверка ставки не выполнена"
        return out + [Result(i, NOT_TESTED, d) for i in ("RTB-01", "RTB-07", "RTB-08", "DEP-07")]
    if status != 200:
        return out + [Result(i, FAIL, f"неожиданный HTTP {status}") for i in ("RTB-01", "RTB-07", "RTB-08", "DEP-07")]
    reason = validate_bid_response(req, body)
    ev = {"request_id": req["id"]}
    if reason:
        d = f"невалидный BidResponse: {reason}"
        return out + [Result(i, FAIL, d, ev) for i in ("RTB-01", "RTB-07", "RTB-08")] + [
            Result("DEP-07", NOT_TESTED, "ответ невалиден", ev)]
    resp = json.loads(body)
    out += [Result("RTB-01", PASS, "200 и валидный BidResponse", ev),
            Result("RTB-07", PASS, "id и impid совпадают с запросом", ev),
            Result("RTB-08", PASS, "цена положительная, валюта допустима", ev)]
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


SCENARIOS = [s_valid_bid, s_auth, s_malformed]
IMPLEMENTED_IDS = {"SSP-01", "SSP-02", "RTB-01", "RTB-03", "RTB-04", "RTB-07", "RTB-08", "DEP-07"}
