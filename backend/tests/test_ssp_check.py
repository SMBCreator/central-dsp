"""Тесты автопроверки подключения SSP (ssp_check): чистые функции."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ssp_check import ip_allowed, make_test_bid_request, validate_bid_response  # noqa: E402


# --- ip_allowed ---------------------------------------------------------------


def test_empty_whitelist_allows_all():
    assert ip_allowed("203.0.113.7", []) is True
    assert ip_allowed(None, []) is True


def test_exact_ip_match():
    assert ip_allowed("203.0.113.7", ["203.0.113.7"]) is True
    assert ip_allowed("203.0.113.8", ["203.0.113.7"]) is False


def test_cidr_match():
    assert ip_allowed("10.1.2.3", ["10.1.0.0/16"]) is True
    assert ip_allowed("10.2.0.1", ["10.1.0.0/16"]) is False
    assert ip_allowed("2001:db8::1", ["2001:db8::/32"]) is True


def test_nonempty_whitelist_requires_ip():
    assert ip_allowed(None, ["203.0.113.7"]) is False
    assert ip_allowed("not-an-ip", ["203.0.113.7"]) is False


def test_garbage_entry_is_fail_closed():
    # S-06: повреждённый whitelist запрещает всё, даже если другая запись совпала.
    assert ip_allowed("203.0.113.7", ["garbage", "", "203.0.113.7"]) is False
    assert ip_allowed("203.0.113.8", ["garbage", ""]) is False
    # Пустые строки сами по себе — не мусор.
    assert ip_allowed("203.0.113.7", ["", "203.0.113.7"]) is True


# --- validate_bid_response ------------------------------------------------------


def _valid_response(price: float = 2.5) -> dict:
    return {
        "id": "req-1",
        "seatbid": [
            {
                "seat": "centraldsp",
                "bid": [
                    {
                        "id": "bid-1",
                        "impid": "1",
                        "price": price,
                        "adm": "<div>ad</div>",
                        "crid": "cr-1",
                        "nurl": "https://dsp.example/rtb/win?bid=x",
                    }
                ],
            }
        ],
    }


def test_valid_response_passes():
    assert validate_bid_response(_valid_response()) == []


def test_none_response_is_reported():
    errors = validate_bid_response(None)
    assert len(errors) == 1 and "no-bid" in errors[0].lower()


def test_missing_fields_detected():
    resp = _valid_response()
    del resp["seatbid"][0]["bid"][0]["adm"]
    del resp["seatbid"][0]["bid"][0]["nurl"]
    errors = validate_bid_response(resp)
    assert any("adm" in e for e in errors)
    assert any("nurl" in e for e in errors)


def test_price_below_floor_detected():
    errors = validate_bid_response(_valid_response(price=0.5), bid_floor=1.0)
    assert any("ниже bid floor" in e for e in errors)


def test_zero_price_detected():
    errors = validate_bid_response(_valid_response(price=0))
    assert any("price" in e for e in errors)


def test_missing_seatbid_detected():
    errors = validate_bid_response({"id": "req-1"})
    assert any("seatbid" in e for e in errors)


# --- make_test_bid_request ------------------------------------------------------


def test_banner_request_shape():
    req = make_test_bid_request("banner", request_id="r1", bid_floor=0.3)
    assert req["id"] == "r1"
    assert req["imp"][0]["banner"]["w"] == 300
    assert req["imp"][0]["bidfloor"] == 0.3
    assert req["test"] == 1
    assert req["site"]["domain"].endswith(".internal")


def test_native_request_has_native_spec():
    req = make_test_bid_request("native", request_id="r2")
    assert "native" in req["imp"][0]
    assert '"ver":"1.2"' in req["imp"][0]["native"]["request"]


def test_video_request_has_video_block():
    req = make_test_bid_request("video", request_id="r3")
    assert req["imp"][0]["video"]["mimes"] == ["video/mp4"]


# --- request_feed_reload_detail (audit R-02) ------------------------------------


def _reload_with(handler, monkeypatch):
    import asyncio

    import httpx

    from ssp_check import request_feed_reload_detail

    monkeypatch.setenv("RTB_API_TOKEN", "t")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        return asyncio.run(request_feed_reload_detail(client))
    finally:
        asyncio.run(client.aclose())


def test_feed_reload_ok(monkeypatch):
    import httpx

    ok, detail = _reload_with(lambda r: httpx.Response(200, json={"ok": True}), monkeypatch)
    assert ok and detail == ""


def test_feed_reload_reports_bidder_error(monkeypatch):
    # Go возвращает 502 + error, когда рефреш не удался: backend не должен
    # выдавать это за успех.
    import httpx

    ok, detail = _reload_with(
        lambda r: httpx.Response(502, json={"ok": False, "error": "feed: backend 503"}), monkeypatch
    )
    assert not ok
    assert "502" in detail and "backend 503" in detail


def test_feed_reload_without_token(monkeypatch):
    import asyncio

    from ssp_check import request_feed_reload_detail

    monkeypatch.delenv("RTB_API_TOKEN", raising=False)
    ok, detail = asyncio.run(request_feed_reload_detail())
    assert not ok and "RTB_API_TOKEN" in detail


# --- F-8 / SSP-10: перечитывание фида на ВСЕХ репликах bidder --------------------


def _fake_dns(monkeypatch, mapping):
    """Подменяет socket.getaddrinfo: имя -> список IP (как embedded DNS compose)."""
    import socket

    real_getaddrinfo = socket.getaddrinfo
    service_names = {"bidder-go", "bidder-a", "bidder-b", "localhost"}

    def fake(host, port, *args, **kwargs):
        if host in mapping:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in mapping[host]]
        if host in service_names:
            raise socket.gaierror(socket.EAI_NONAME, "no such host")
        return real_getaddrinfo(host, port, *args, **kwargs)  # всё прочее — настоящий резолвер

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def _reload_all(handler, monkeypatch, *, bidder_url="http://bidder-go:8090"):
    import asyncio

    import httpx

    import ssp_check

    monkeypatch.setenv("RTB_API_TOKEN", "t")
    monkeypatch.setattr(ssp_check, "BIDDER_URL", bidder_url)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        return asyncio.run(ssp_check.request_feed_reload_detail(client))
    finally:
        asyncio.run(client.aclose())


def test_feed_reload_hits_every_replica_behind_service_name(monkeypatch):
    """Имя сервиса резолвится в адреса всех реплик (compose DNS): reload уходит на каждую."""
    import httpx

    monkeypatch.delenv("BIDDER_URLS", raising=False)
    _fake_dns(monkeypatch, {"bidder-go": ["172.18.0.5", "172.18.0.6", "172.18.0.7"]})
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.url.host, req.url.port, req.url.path, req.headers.get("x-centraldsp-internal-check")))
        return httpx.Response(200, json={"ok": True})

    ok, detail = _reload_all(handler, monkeypatch)
    assert ok and detail == ""
    assert sorted(seen) == [
        ("172.18.0.5", 8090, "/internal/feed/reload", "t"),
        ("172.18.0.6", 8090, "/internal/feed/reload", "t"),
        ("172.18.0.7", 8090, "/internal/feed/reload", "t"),
    ]


def test_feed_reload_explicit_bidder_urls_win_over_dns(monkeypatch):
    import httpx

    monkeypatch.setenv("BIDDER_URLS", "http://bidder-a:8090, http://bidder-b:8090/ ,http://bidder-a:8090")
    _fake_dns(monkeypatch, {"bidder-go": ["172.18.0.5", "172.18.0.6"]})
    hosts = []

    def handler(req: httpx.Request):
        hosts.append(req.url.host)
        return httpx.Response(200, json={"ok": True})

    ok, _ = _reload_all(handler, monkeypatch)
    assert ok
    assert sorted(hosts) == ["bidder-a", "bidder-b"]  # дубль схлопнут, DNS не используется


def test_feed_reload_one_replica_failing_is_not_success(monkeypatch):
    """Остальные реплики перечитывают фид, но итог НЕ ok и называет упавшую реплику."""
    import httpx

    monkeypatch.delenv("BIDDER_URLS", raising=False)
    _fake_dns(monkeypatch, {"bidder-go": ["172.18.0.5", "172.18.0.6"]})
    reloaded = []

    def handler(req: httpx.Request):
        if req.url.host == "172.18.0.6":
            return httpx.Response(502, json={"ok": False, "error": "feed: backend 503"})
        reloaded.append(req.url.host)
        return httpx.Response(200, json={"ok": True})

    ok, detail = _reload_all(handler, monkeypatch)
    assert reloaded == ["172.18.0.5"]
    assert not ok
    assert "172.18.0.6" in detail and "502" in detail and "backend 503" in detail
    assert "172.18.0.5" not in detail


def test_feed_reload_unreachable_replica_is_reported(monkeypatch):
    import httpx

    monkeypatch.delenv("BIDDER_URLS", raising=False)
    _fake_dns(monkeypatch, {"bidder-go": ["172.18.0.5", "172.18.0.6"]})

    def handler(req: httpx.Request):
        if req.url.host == "172.18.0.6":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={"ok": True})

    ok, detail = _reload_all(handler, monkeypatch)
    assert not ok and "172.18.0.6" in detail and "ConnectError" in detail


@pytest.mark.parametrize("bidder_url", ["http://127.0.0.1:8090", "http://localhost:8090", "http://[::1]:8090"])
def test_feed_reload_literal_ip_and_localhost_are_not_expanded(monkeypatch, bidder_url):
    import httpx

    monkeypatch.delenv("BIDDER_URLS", raising=False)
    _fake_dns(monkeypatch, {"localhost": ["127.0.0.1", "127.0.0.2"]})
    urls = []

    def handler(req: httpx.Request):
        urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    ok, _ = _reload_all(handler, monkeypatch, bidder_url=bidder_url)
    assert ok and urls == [bidder_url + "/internal/feed/reload"]


def test_feed_reload_dns_failure_falls_back_to_configured_url(monkeypatch):
    import httpx

    monkeypatch.delenv("BIDDER_URLS", raising=False)
    _fake_dns(monkeypatch, {})  # любое имя -> gaierror
    urls = []

    def handler(req: httpx.Request):
        urls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    ok, _ = _reload_all(handler, monkeypatch)
    assert ok and urls == ["http://bidder-go:8090/internal/feed/reload"]
