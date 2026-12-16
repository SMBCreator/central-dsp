"""F-11 / TGT-02: окно кампании (start_date, end_date) считается по бизнес-дню МСК, а не по CURRENT_DATE БД (UTC).

Дата UTC меняется в 03:00 МСК. Окно 21:00-24:00 UTC (00:00-03:00 МСК) раньше давало кампании старт на 3 ч позже полуночи
МСК и лишние 3 ч показа после end_date. «Сейчас» подменяется через business_day.now_utc, даты кампаний выбраны в далёком
будущем, чтобы CURRENT_DATE БД (реальная дата) не мог совпасть с ними случайно. Требует DATABASE_URL.
"""
import asyncio
import json
import os
import re
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DATABASE_URL = os.environ.get("DATABASE_URL")

import business_day  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
FEED_TOKEN = "feed-f11-token"

START = date(2031, 3, 11)   # кампания «стартует 11 марта»
END = date(2031, 3, 10)     # кампания «заканчивается 10 марта включительно»

T_BEFORE_MIDNIGHT_MSK = datetime(2031, 3, 10, 20, 59, tzinfo=timezone.utc)   # 23:59 МСК 10.03, дата UTC 10.03
T_AFTER_MIDNIGHT_MSK = datetime(2031, 3, 10, 21, 1, tzinfo=timezone.utc)     # 00:01 МСК 11.03, дата UTC всё ещё 10.03
T_AFTER_UTC_MIDNIGHT = datetime(2031, 3, 11, 0, 1, tzinfo=timezone.utc)      # 03:01 МСК 11.03, дата UTC 11.03


def test_campaign_window_sql_has_no_database_clock():
    """Обе выборки кандидатов (фид для Go и Python-референс) не должны сравнивать даты с часами БД."""
    for rel in ("routers/bidder_feed.py", "routers/rtb.py"):
        src = (BACKEND / rel).read_text(encoding="utf-8")
        window = re.findall(r"c\.(?:start|end)_date[^\n]*", src)
        assert window, f"{rel}: условие окна кампании не найдено"
        assert not any("CURRENT_DATE" in line or "now()" in line.lower() for line in window), (rel, window)


pg = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


@pytest.fixture
def env(monkeypatch):
    import db

    monkeypatch.setenv("RTB_API_TOKEN", FEED_TOKEN)
    monkeypatch.delenv("ORD_FEED_GATE", raising=False)
    db._pool = None
    yield
    db._pool = None


async def _campaign(conn, uid, adv, name, *, start_date=None, end_date=None):
    camp = await conn.fetchval(
        """INSERT INTO campaigns (advertiser_id, user_id, name, status, daily_budget, total_budget, start_date, end_date)
           VALUES ($1,$2,$3,'active',100,0,$4,$5) RETURNING id""",
        adv, uid, name, start_date, end_date,
    )
    await conn.fetchval(
        """INSERT INTO line_items (campaign_id, user_id, name, bid_price, status, targeting)
           VALUES ($1,$2,'li',1.5,'active',$3::jsonb) RETURNING id""",
        camp, uid, json.dumps({"geo_countries": ["US"]}),  # не РФ: erid не требуется
    )
    await conn.execute(
        """INSERT INTO creatives (campaign_id, user_id, name, type, width, height, asset_url, click_url, status)
           VALUES ($1,$2,'b','banner',300,250,'http://a/i.png','http://x','approved')""",
        camp, uid,
    )
    return str(camp)


async def _feed_campaigns():
    import httpx
    from fastapi import FastAPI

    import routers.bidder_feed as feed

    app = FastAPI()
    app.include_router(feed.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/rtb-feed/campaigns", headers={"Authorization": f"Bearer {FEED_TOKEN}"})
        assert r.status_code == 200, r.text
        return {str(x["campaign_id"]) for x in r.json()["candidates"]}


@pg
def test_feed_uses_business_day_msk_for_campaign_window(env, monkeypatch):
    import asyncpg

    async def scenario():
        conn = await asyncpg.connect(DATABASE_URL)
        uid = await conn.fetchval(
            "INSERT INTO users (email, password_hash, name, role) VALUES ($1,'x','f11','admin') RETURNING id",
            f"f11-{uuid.uuid4()}@test.local",
        )
        adv = await conn.fetchval(
            "INSERT INTO advertisers (user_id, name, status, balance) VALUES ($1,'adv','active',1000) RETURNING id", uid
        )
        try:
            starts = await _campaign(conn, uid, adv, "starts 11.03", start_date=START)
            ends = await _campaign(conn, uid, adv, "ends 10.03", end_date=END)
            always = await _campaign(conn, uid, adv, "no dates")

            async def present_at(moment):
                monkeypatch.setattr(business_day, "now_utc", lambda: moment)
                return await _feed_campaigns()

            before = await present_at(T_BEFORE_MIDNIGHT_MSK)       # 23:59 МСК 10.03
            assert starts not in before and ends in before and always in before

            after_msk = await present_at(T_AFTER_MIDNIGHT_MSK)     # 00:01 МСК 11.03: именно окно 21:00-24:00 UTC
            assert starts in after_msk, "кампания со start_date=11.03 должна стартовать в 00:00 МСК, а не в 03:00"
            assert ends not in after_msk, "кампания с end_date=10.03 должна закончиться в 00:00 МСК 11.03, а не в 03:00"
            assert always in after_msk

            after_utc = await present_at(T_AFTER_UTC_MIDNIGHT)     # 03:01 МСК: старый и новый расчёт совпадают
            assert starts in after_utc and ends not in after_utc and always in after_utc
        finally:
            await conn.execute("DELETE FROM campaigns WHERE user_id = $1", uid)
            await conn.execute("DELETE FROM advertisers WHERE user_id = $1", uid)
            await conn.execute("DELETE FROM users WHERE id = $1", uid)
            await conn.close()

    asyncio.run(scenario())
