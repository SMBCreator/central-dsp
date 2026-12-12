"""Минимальный HTTP-клиент и генератор OpenRTB-запросов для имитатора SSP (только stdlib)."""
import ipaddress
import json
import math
import re
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlparse

TOKEN_HEADER = "X-CentralDSP-Token"


def http(method, url, body=None, headers=None, timeout=5.0):
    """(status, body_bytes). status 0 = сеть недоступна/таймаут."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b""


def make_bid_request(run_id, tmax_ms=300):
    """Запрос ВСЕГДА с test=1: биддер не резервирует бюджет и не списывает деньги."""
    return {
        "id": f"t-{run_id}-{uuid.uuid4().hex[:12]}",
        "test": 1,
        "imp": [{"id": "1", "banner": {"w": 300, "h": 250, "format": [{"w": 300, "h": 250}]},
                 "bidfloor": 0.1, "bidfloorcur": "RUB"}],
        "site": {"id": "site-1", "domain": "example.ru", "page": "https://example.ru/news"},
        "device": {"ua": "Mozilla/5.0 (cdsp-test)", "ip": "203.0.113.10", "os": "Android",
                   "devicetype": 1, "ifa": str(uuid.uuid4()), "geo": {"country": "RUS"}},
        "user": {"id": str(uuid.uuid4())},
        "at": 1, "tmax": tmax_ms, "cur": ["RUB"],
    }


def validate_bid_response(req, body):
    """None, если тело — валидный BidResponse на этот запрос; иначе причина."""
    try:
        resp = json.loads(body)
    except ValueError:
        return "not json"
    if not isinstance(resp, dict):
        return "not an object"
    if resp.get("id") != req["id"]:
        return f"id mismatch: {resp.get('id')!r}"
    seatbids = resp.get("seatbid")
    if not isinstance(seatbids, list) or not seatbids:
        return "empty seatbid on HTTP 200"
    if req.get("cur") and resp.get("cur") not in req["cur"]:
        return f"cur {resp.get('cur')!r} not accepted by request"
    imps = {i["id"]: i for i in req["imp"]}
    for sb in seatbids:
        bids = sb.get("bid") if isinstance(sb, dict) else None
        if not isinstance(bids, list) or not bids:
            return "seatbid without bids"
        for b in bids:
            if not isinstance(b, dict) or not b.get("id"):
                return "bid without id"
            if b.get("impid") not in imps:
                return f"bid.impid {b.get('impid')!r} not in request"
            price = b.get("price")
            if (not isinstance(price, (int, float)) or isinstance(price, bool) or not math.isfinite(price)
                    or not price > 0):
                return f"bid.price invalid: {price!r}"
            imp = imps[b["impid"]]
            floor = imp.get("bidfloor") or 0
            floor_cur = imp.get("bidfloorcur") or (req.get("cur") or ["USD"])[0]
            # Floor сравним только в одной валюте; иначе нужен курс DSP, его здесь нет.
            if floor and floor_cur == resp.get("cur") and price < floor:
                return f"bid.price {price} below bidfloor {floor} {floor_cur}"
            if not b.get("adm") and not b.get("nurl"):
                return "bid without adm and nurl"
    return None


def contract_observations(resp):
    """RTB-09: (ошибки, замечания) по crid/seat/adomain/adm. Ошибки — структурный брак,
    замечания — то, что может нарушать контракт конкретного SSP (контракт не задан)."""
    errors, notes = [], []
    for sb in resp.get("seatbid", []):
        if not sb.get("seat"):
            notes.append("seatbid.seat пуст")
        for b in sb.get("bid", []):
            if not isinstance(b.get("crid"), str) or not b["crid"]:
                errors.append(f"bid {b.get('id')}: нет crid")
            if not b.get("adm"):
                errors.append(f"bid {b.get('id')}: нет adm")
            ad = b.get("adomain")
            if ad is None:
                notes.append(f"bid {b.get('id')}: нет adomain")
            elif not isinstance(ad, list) or not all(isinstance(d, str) and "." in d and "/" not in d for d in ad):
                errors.append(f"bid {b.get('id')}: adomain не список доменов: {ad!r}")
    return errors, notes


_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")


def extract_urls(resp):
    """Все URL из nurl/burl/lurl/adm реального ответа (не конструируются вручную)."""
    urls = []
    for sb in resp.get("seatbid", []):
        for b in sb.get("bid", []):
            for k in ("nurl", "burl", "lurl"):
                if b.get(k):
                    urls.append(b[k])
            urls.extend(_URL_RE.findall(b.get("adm") or ""))
    return urls


def public_url_problem(url):
    """Причина, по которой URL не годится как публичный callback; None, если годится."""
    p = urlparse(url)
    if p.scheme != "https":
        return f"не https: {p.scheme or 'нет схемы'}"
    host = p.hostname or ""
    if not host:
        return "нет хоста"
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return f"внутреннее имя хоста: {host}"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return f"приватный/loopback IP: {host}"
    except ValueError:
        if "." not in host:
            return f"имя без домена (похоже на Docker-сервис): {host}"
    if p.port in (8000, 8090, 3000, 5432, 6379):
        return f"внутренний порт в публичной ссылке: {p.port}"
    # Двойной префикс (EVENT_BASE_URL с /api) или пустой сегмент: хост верный, но маршрут 404.
    if "/api/api/" in p.path or "//" in p.path:
        return f"битый путь (двойной префикс/пустой сегмент): {p.path}"
    return None
