"""Пре-SSP аудит, разделы G/H: деньги через HTTP-обработчики /rtb/win и /rtb/burl.

test_billing.py доказывает идемпотентность bill_win на уровне ядра. Здесь —
уровень обработчиков, как их дёргает SSP: настоящая подпись событий, настоящий
Postgres, конкурентные дубли с нескольких соединений, Redis выключен (быстрый
дедуп недоступен — остаётся только БД). Бухгалтерия резерва Redis (settle_win /
win_pending) заменена записью вызовов: источник истины по деньгам — ledger.

MON-01 win списывает ровно clearing/1000 один раз; MON-02 nurl при burl-режиме
не списывает, первый burl — да; MON-03 повторы; MON-04 конкурентные дубли;
MON-08 clamp; MON-09 неподставленный макрос; MON-18 чужой баланс не меняется;
EVT-02 подделанная подпись / подменённый bid; EVT-03 неизвестный и просроченный бид.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from decimal import Decimal

import asyncpg
import pytest
from fastapi import HTTPException

from routers import rtb as rtb_module
from tokens import sign_event_token

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")

BID_PRICE = 100.0
RACERS = 10


class _FailingRedis:
    async def exists(self, *_):
        raise ConnectionError("redis down")

    async def set(self, *_, **__):
        raise ConnectionError("redis down")

    async def get(self, *_):
        return None


async def _setup(conn, *, billing_event: str) -> dict:
    tag = uuid.uuid4().hex[:8]
    ids: dict = {}
    for side in ("own", "other"):
        uid = await conn.fetchval(
            "INSERT INTO users (email, password_hash, name, role) VALUES ($1, 'x', 'race', 'advertiser') RETURNING id",
            f"race-{side}-{tag}@test.local",
        )
        adv = await conn.fetchval(
            "INSERT INTO advertisers (user_id, name, status, balance) VALUES ($1, 'race', 'active', 100) RETURNING id",
            uid,
        )
        camp = await conn.fetchval(
            """INSERT INTO campaigns (advertiser_id, user_id, name, status, daily_budget, total_budget)
               VALUES ($1, $2, 'race', 'active', 1000, 1000) RETURNING id""",
            adv, uid,
        )
        li = await conn.fetchval(
            """INSERT INTO line_items (campaign_id, user_id, name, bid_type, bid_price, daily_budget)
               VALUES ($1, $2, 'race', 'cpm', $3, 1000) RETURNING id""",
            camp, uid, BID_PRICE,
        )
        ids[side] = {"user": uid, "adv": adv, "camp": camp, "li": li}
    ids["sp"] = await conn.fetchval(
        """INSERT INTO supply_partners (user_id, name, endpoint_key, billing_event)
           VALUES ($1, 'race-ssp', $2, $3) RETURNING id""",
        ids["own"]["user"], f"race-{tag}", billing_event,
    )
    return ids


async def _teardown(conn, ids) -> None:
    users = [ids[s]["user"] for s in ("own", "other")]
    camps = [ids[s]["camp"] for s in ("own", "other")]
    await conn.execute("DELETE FROM bid_event_once WHERE bid_id LIKE 'race-%'")
    await conn.execute("DELETE FROM bid_events WHERE campaign_id = ANY($1::uuid[])", camps)
    await conn.execute("DELETE FROM stats_hourly WHERE campaign_id = ANY($1::uuid[])", camps)
    await conn.execute("DELETE FROM domain_stats_hourly WHERE campaign_id = ANY($1::uuid[])", camps)
    await conn.execute("ALTER TABLE transactions DISABLE TRIGGER trg_transactions_append_only")
    await conn.execute("DELETE FROM transactions WHERE user_id = ANY($1::uuid[])", users)
    await conn.execute("ALTER TABLE transactions ENABLE TRIGGER trg_transactions_append_only")
    await conn.execute("DELETE FROM supply_partners WHERE id = $1", ids["sp"])
    for s in ("own", "other"):
        await conn.execute("DELETE FROM line_items WHERE id = $1", ids[s]["li"])
        await conn.execute("DELETE FROM campaigns WHERE id = $1", ids[s]["camp"])
        await conn.execute("DELETE FROM advertisers WHERE id = $1", ids[s]["adv"])
        await conn.execute("DELETE FROM users WHERE id = $1", ids[s]["user"])


def _row(ids, bid: str) -> dict:
    own = ids["own"]
    return {
        "bid_id": bid, "imp_id": "1", "campaign_id": own["camp"], "line_item_id": own["li"],
        "creative_id": uuid.uuid4(), "supply_partner_id": ids["sp"], "device_type": "desktop",
        "geo_country": "RU", "ad_type": "banner", "domain": "race.example", "os": "linux",
        "browser": "chrome", "bundle": None, "publisher_id": None, "tagid": None,
        "geo_region": None, "geo_city": None, "price": BID_PRICE, "is_test": False,
        "advertiser_id": str(own["adv"]), "reserve": BID_PRICE / 1000, "has_total": 1, "has_li": 1,
        "business_date": "2026-12-11",
    }


async def _money(conn, ids, bid: str) -> dict:
    own, other = ids["own"], ids["other"]
    return {
        "spend_rows": await conn.fetchval(
            "SELECT count(*) FROM transactions WHERE bid_id = $1 AND type = 'spend'", bid),
        "spent": await conn.fetchval(
            "SELECT coalesce(-sum(amount), 0) FROM transactions WHERE bid_id = $1 AND type = 'spend'", bid),
        "balance": await conn.fetchval("SELECT balance FROM advertisers WHERE id = $1", own["adv"]),
        "other_balance": await conn.fetchval("SELECT balance FROM advertisers WHERE id = $1", other["adv"]),
        "wins": await conn.fetchval(
            "SELECT coalesce(sum(wins), 0) FROM stats_hourly WHERE campaign_id = $1", own["camp"]),
        "billable": await conn.fetchval(
            "SELECT coalesce(sum(billable_imps), 0) FROM stats_hourly WHERE campaign_id = $1", own["camp"]),
        "stats_spend": await conn.fetchval(
            "SELECT coalesce(sum(spend), 0) FROM stats_hourly WHERE campaign_id = $1", own["camp"]),
        "events": await conn.fetchval("SELECT count(*) FROM bid_events WHERE bid_id = $1", bid),
    }


def _run(monkeypatch, billing_event: str, body):
    monkeypatch.setenv("EVENT_TOKEN_SECRET", "race-test-secret-0123456789abcdef0123456789")
    monkeypatch.delenv("RTB_ALLOW_UNSIGNED_EVENTS", raising=False)

    async def main():
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=RACERS * 2 + 4)
        async with pool.acquire() as conn:
            ids = await _setup(conn, billing_event=billing_event)
        rows: dict[str, dict] = {}
        redis_calls: list[str] = []

        async def fake_find_bid(_pool, bid):
            return rows.get(bid)

        async def fake_get_pool():
            return pool

        async def fake_settle_win(res, cost, assume_released=False):
            redis_calls.append(f"settle:{res['bid_id']}:{cost}")
            return 1

        async def fake_win_pending(res):
            redis_calls.append(f"pending:{res['bid_id']}")
            return 1

        monkeypatch.setattr(rtb_module, "_find_bid", fake_find_bid)
        monkeypatch.setattr(rtb_module, "get_pool", fake_get_pool)
        monkeypatch.setattr(rtb_module, "get_redis", lambda: _FailingRedis())
        monkeypatch.setattr(rtb_module, "settle_win", fake_settle_win)
        monkeypatch.setattr(rtb_module, "win_pending", fake_win_pending)
        monkeypatch.setattr(rtb_module, "_fire_and_forget", lambda coro: coro.close())
        rtb_module.reset_billing_event_cache()

        def new_bid(**overrides) -> tuple[str, str]:
            bid = f"race-{uuid.uuid4().hex}"
            rows[bid] = {**_row(ids, bid), **overrides}
            return bid, sign_event_token(bid)

        try:
            await body(pool, ids, new_bid, redis_calls)
        finally:
            rtb_module.reset_billing_event_cache()
            async with pool.acquire() as conn:
                await _teardown(conn, ids)
            await pool.close()

    asyncio.run(main())


def test_win_mode_concurrent_and_repeated_wins_bill_exactly_once(monkeypatch):
    """MON-01/03/04/18: 10 параллельных + 10 последовательных nurl = одно списание 80/1000."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        racing = await asyncio.gather(*[rtb_module.win_notice(bid=token, price="80") for _ in range(RACERS)])
        repeats = [await rtb_module.win_notice(bid=token, price="80") for _ in range(RACERS)]
        billed = [r for r in racing + repeats if not r.get("duplicate")]
        assert billed == [{"ok": True}], racing + repeats

        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spend_rows"] == 1
        assert m["spent"] == Decimal("0.08")
        assert m["balance"] == Decimal("100") - Decimal("0.08")
        assert m["other_balance"] == Decimal("100")
        assert (m["wins"], m["billable"]) == (1, 1)
        assert m["stats_spend"] == Decimal("0.08")
        assert m["events"] == 1
        assert redis_calls == [f"settle:{bid}:0.08"]

    _run(monkeypatch, "win", body)


def test_burl_mode_nurl_never_bills_and_racing_burls_bill_once(monkeypatch):
    """MON-02/03/04: nurl только считает win; гонка burl и повторных nurl = одно списание."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        wins = await asyncio.gather(*[rtb_module.win_notice(bid=token, price="80") for _ in range(RACERS)])
        assert sum(1 for r in wins if r.get("pending_burl")) == 1, wins
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spend_rows"] == 0 and m["balance"] == Decimal("100")
        assert (m["wins"], m["billable"]) == (1, 0)

        mixed = [rtb_module.billing_notice(bid=token, price="80") for _ in range(RACERS)]
        mixed += [rtb_module.win_notice(bid=token, price="80") for _ in range(RACERS // 2)]
        results = await asyncio.gather(*mixed)
        assert sum(1 for r in results if "late" in r) == 1, results

        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spend_rows"] == 1
        assert m["spent"] == Decimal("0.08")
        assert m["balance"] == Decimal("100") - Decimal("0.08")
        assert m["other_balance"] == Decimal("100")
        assert (m["wins"], m["billable"]) == (1, 1)
        assert redis_calls == [f"pending:{bid}", f"settle:{bid}:0.08"]

    _run(monkeypatch, "burl", body)


def test_racing_impressions_and_clicks_count_once(monkeypatch):
    """EVT-04: повторы imp/click (параллельно и подряд) не растят счётчики."""

    async def body(pool, ids, new_bid, _redis_calls):
        bid, token = new_bid()
        calls = [rtb_module.impression(token) for _ in range(RACERS)]
        calls += [rtb_module.click(token, beacon=1) for _ in range(RACERS)]
        await asyncio.gather(*calls)
        await rtb_module.impression(token)
        await rtb_module.click(token, beacon=1)
        async with pool.acquire() as conn:
            stats = await conn.fetchrow(
                """SELECT coalesce(sum(impressions), 0) imps, coalesce(sum(clicks), 0) clicks,
                          coalesce(sum(spend), 0) spend
                   FROM stats_hourly WHERE campaign_id = $1""",
                ids["own"]["camp"],
            )
            events = await conn.fetch(
                "SELECT event_type, count(*) n FROM bid_events WHERE bid_id = $1 GROUP BY 1", bid)
        assert (stats["imps"], stats["clicks"], stats["spend"]) == (1, 1, 0)
        assert {r["event_type"]: r["n"] for r in events} == {"impression": 1, "click": 1}

    _run(monkeypatch, "win", body)


@pytest.mark.parametrize(
    "reported, expected_cost",
    [
        ("500", Decimal("0.1")),  # MON-08: выше ставки -> clamp к ставке 100
        ("${AUCTION_PRICE}", Decimal("0.1")),  # MON-09: не произвольная сумма, не выше ставки
        ("%24%7BAUCTION_PRICE%7D", Decimal("0.1")),
    ],
)
def test_reported_price_never_bills_above_our_bid(monkeypatch, reported, expected_cost):
    async def body(pool, ids, new_bid, _redis_calls):
        bid, token = new_bid()
        assert await rtb_module.win_notice(bid=token, price=reported) == {"ok": True}
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spent"] == expected_cost
        assert m["balance"] == Decimal("100") - expected_cost

    _run(monkeypatch, "win", body)


REJECTED_PRICES = ["0", "0.0", "-5", "-0.01", "nan", "NaN", "inf", "-inf", "Infinity", "abc", "1,5", "0x10", "1e-9"]


def _rejected_counter() -> float:
    from obs_metrics import snapshot

    return snapshot()["counters"].get("rtb_clearing_price_rejected_total", 0.0)


async def _assert_untouched(pool, ids, bid, redis_calls, *, wins=0):
    async with pool.acquire() as conn:
        m = await _money(conn, ids, bid)
        once = await conn.fetchval("SELECT count(*) FROM bid_event_once WHERE bid_id = $1 AND kind IN ('win','burl')", bid)
    assert m["spend_rows"] == 0 and m["spent"] == 0, m
    assert m["balance"] == Decimal("100") and m["other_balance"] == Decimal("100"), m
    assert (m["billable"], m["stats_spend"]) == (0, 0), m
    assert m["wins"] == wins, m
    # Отказ не «сжигает» дедуп: валидный повтор от SSP ещё должен списать.
    assert once == wins, once
    assert not any(c.startswith("settle:") for c in redis_calls), redis_calls


@pytest.mark.parametrize("reported", REJECTED_PRICES)
def test_f9_win_mode_rejects_invalid_clearing_price_without_billing(monkeypatch, reported):
    """F-9 / MON-07: цена <= 0, NaN/inf, нечисловая — 400, списания нет, метрика, резерв не трогаем (TTL)."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        before = _rejected_counter()
        with pytest.raises(HTTPException) as exc:
            await rtb_module.win_notice(bid=token, price=reported)
        assert exc.value.status_code == 400
        assert _rejected_counter() == before + 1
        await _assert_untouched(pool, ids, bid, redis_calls)
        assert redis_calls == []  # резерв Redis не переводится и не освобождается: его снимет TTL

        # Повтор с корректной ценой списывает ровно один раз.
        assert await rtb_module.win_notice(bid=token, price="80") == {"ok": True}
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert (m["spend_rows"], m["spent"]) == (1, Decimal("0.08"))

    _run(monkeypatch, "win", body)


@pytest.mark.parametrize("reported", ["", None])
def test_f9_empty_price_behaviour_unchanged_first_price_default(monkeypatch, reported):
    """Пустая/отсутствующая цена: поведение не менялось (списание по ставке) до согласования с SSP."""

    async def body(pool, ids, new_bid, _redis_calls):
        bid, token = new_bid()
        before = _rejected_counter()
        assert await rtb_module.win_notice(bid=token, price=reported) == {"ok": True}
        assert _rejected_counter() == before
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert (m["spend_rows"], m["spent"]) == (1, Decimal("0.1"))

    _run(monkeypatch, "win", body)


@pytest.mark.parametrize("reported", ["0", "-5", "nan", "abc"])
def test_f9_burl_mode_rejects_invalid_price_on_burl_and_still_bills_valid_retry(monkeypatch, reported):
    """burl-режим: деньги двигает burl, его невалидная цена отклоняется (400); nurl цену не использует
    и по-прежнему только считает win; корректный burl после отказа списывает один раз."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        assert (await rtb_module.win_notice(bid=token, price=reported)).get("pending_burl") is True
        before = _rejected_counter()
        with pytest.raises(HTTPException) as exc:
            await rtb_module.billing_notice(bid=token, price=reported)
        assert exc.value.status_code == 400
        assert _rejected_counter() == before + 1
        await _assert_untouched(pool, ids, bid, redis_calls, wins=1)

        res = await rtb_module.billing_notice(bid=token, price="80")
        assert res.get("ok") is True and "duplicate" not in res
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert (m["spend_rows"], m["spent"]) == (1, Decimal("0.08"))

    _run(monkeypatch, "burl", body)


UNUSED_PRICE_CASES = ["0", "-5", "nan", "inf", "abc", "AUDIT", "${AUCTION_PRICE:B64}", "1e-9"]


@pytest.mark.parametrize("billing_event", ["win", "burl"])
def test_f9_cpc_bid_never_gets_400_and_never_pays_on_win_or_burl(monkeypatch, billing_event):
    """CPC: деньги списывает click, цена клиринга на win/burl не используется -> невалидная цена
    не даёт 400 ни на /win, ни на /burl, баланс не меняется, метрика отказов не растёт."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid(bid_type="cpc", bid_cpc=5.0)
        before = _rejected_counter()
        for reported in UNUSED_PRICE_CASES:
            win = await rtb_module.win_notice(bid=token, price=reported)
            assert win.get("cpc") is True or win.get("duplicate") is True, (reported, win)
            if billing_event == "burl":
                burl = await rtb_module.billing_notice(bid=token, price=reported)
                assert burl.get("cpc") is True or burl.get("duplicate") is True, (reported, burl)
            else:
                assert (await rtb_module.billing_notice(bid=token, price=reported)).get("ignored")
        assert _rejected_counter() == before
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spend_rows"] == 0 and m["spent"] == 0, m
        assert m["balance"] == Decimal("100") and m["other_balance"] == Decimal("100"), m
        # CPC burl по дизайну (R-03) считает billable-показ один раз и без денег.
        assert (m["billable"], m["stats_spend"]) == ((1 if billing_event == "burl" else 0), 0), m
        assert m["wins"] == 1, m  # win посчитан один раз, повторы дедуплицированы

    _run(monkeypatch, billing_event, body)


@pytest.mark.parametrize("billing_event", ["win", "burl"])
def test_f9_test_bid_never_gets_400_and_never_pays(monkeypatch, billing_event):
    """test=1: деньги не двигаются; невалидная цена не отклоняется (SSP проверяет интеграцию), в журнал идёт ставка."""

    async def body(pool, ids, new_bid, _redis_calls):
        bid, token = new_bid(is_test=True)
        before = _rejected_counter()
        for reported in UNUSED_PRICE_CASES:
            assert await rtb_module.win_notice(bid=token, price=reported) == {"ok": True, "test": True}
            if billing_event == "burl":
                assert (await rtb_module.billing_notice(bid=token, price=reported)).get("test") is True
        assert _rejected_counter() == before
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert m["spend_rows"] == 0 and m["balance"] == Decimal("100"), m

    _run(monkeypatch, billing_event, body)


def test_f9_burl_mode_nurl_with_invalid_price_is_not_rejected(monkeypatch):
    """nurl партнёра burl цену не использует: невалидная цена не отклоняется, win считается, денег нет."""

    async def body(pool, ids, new_bid, _redis_calls):
        bid, token = new_bid()
        before = _rejected_counter()
        res = await rtb_module.win_notice(bid=token, price="AUDIT")
        assert res.get("pending_burl") is True, res
        assert _rejected_counter() == before
        async with pool.acquire() as conn:
            m = await _money(conn, ids, bid)
        assert (m["spend_rows"], m["wins"]) == (0, 1)

    _run(monkeypatch, "burl", body)


UNSUPPORTED_FORMATS = [
    "AUDIT", "${AUCTION_PRICE:B64}", "d2hhdGV2ZXI-_A==", "\u0663.5", "1_000", "x" * 5000, "5\x00", "%00", "'; DROP TABLE advertisers;--",
]


def test_f9_unsupported_price_formats_give_http_400_and_metric_not_500(monkeypatch):
    """Через настоящий HTTP-стек (маршрутизация, декодирование query): 400 + метрика, 5xx нет, денег нет.
    Адаптеры форматов цены под конкретную SSP (шифрованная цена, AUDIT, ${AUCTION_PRICE:B64}) — отдельный пункт плана."""
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(rtb_module.router)

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        before = _rejected_counter()
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for fmt in UNSUPPORTED_FORMATS:
                r = await c.get("/rtb/win", params={"bid": token, "price": fmt})
                assert r.status_code == 400, (fmt[:30], r.status_code, r.text[:100])
                assert r.json() == {"detail": "Invalid clearing price"}
        assert _rejected_counter() == before + len(UNSUPPORTED_FORMATS)
        await _assert_untouched(pool, ids, bid, redis_calls)

    _run(monkeypatch, "win", body)


def test_forged_unknown_and_expired_tokens_move_no_money(monkeypatch):
    """EVT-02/03: подделка, подменённый bid, неизвестный и просроченный бид."""

    async def body(pool, ids, new_bid, redis_calls):
        bid, token = new_bid()
        other_bid, _ = new_bid()
        version, _, exp, sig = token.split(".")
        forged = {
            "bad signature": f"{version}.{bid}.{exp}.{'0' * len(sig)}",
            "swapped bid id": f"{version}.{other_bid}.{exp}.{sig}",
            "bare bid id": bid,
            "expired": sign_event_token(bid, ttl=-5),
        }
        for label, bad in forged.items():
            for handler in (rtb_module.win_notice, rtb_module.billing_notice):
                with pytest.raises(HTTPException) as exc:
                    await handler(bid=bad, price="80")
                assert exc.value.status_code == 403, (label, handler.__name__)

        unknown = sign_event_token(f"race-unknown-{uuid.uuid4().hex}")
        for handler in (rtb_module.win_notice, rtb_module.billing_notice):
            with pytest.raises(HTTPException) as exc:
                await handler(bid=unknown, price="80")
            assert exc.value.status_code == 404

        async with pool.acquire() as conn:
            for b in (bid, other_bid):
                m = await _money(conn, ids, b)
                assert (m["spend_rows"], m["events"]) == (0, 0), (b, m)
            assert await conn.fetchval(
                "SELECT balance FROM advertisers WHERE id = $1", ids["own"]["adv"]) == Decimal("100")
            assert await conn.fetchval(
                "SELECT count(*) FROM bid_event_once WHERE bid_id LIKE 'race-%'") == 0
        assert redis_calls == []

    _run(monkeypatch, "win", body)
