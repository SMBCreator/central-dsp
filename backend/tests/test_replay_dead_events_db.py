"""F-14 follow-up: ops/replay_dead_events.py на живом Postgres (не FakePool).

FakePool не доказывает ни ON CONFLICT в rtb_events_inbox, ни атомарность
транзакции, ни отсутствие двойного stats_hourly.bids. Здесь persist_batch(...,
last_id=None) идёт в настоящую БД; Redis — fakeredis (его семантика XADD/XDEL
тут не предмет проверки).

Проверяем: события из dead-stream попадают в bid_events и stats_hourly.bids ровно
один раз; курсор rtb_events_cursor не двигается; повтор, повтор под новым stream id,
событие, уже записанное consumer-ом, и два параллельных replay не задваивают bids.
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import asyncpg
import fakeredis.aioredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import events_consumer as ec  # noqa: E402
from ops.replay_dead_events import replay_dead  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


def _fields(camp, bid_id, ts="1757000000"):
    return {
        "type": "bid", "bid_id": bid_id, "imp_id": "1",
        "campaign_id": str(camp), "line_item_id": "", "creative_id": "",
        "supply_partner_id": "", "price": "10", "device_type": "mobile",
        "geo_country": "RU", "ad_type": "banner", "domain": "x.ru", "is_test": "0", "ts": ts,
    }


async def _counts(pool, camp, bid_ids, src_ids):
    async with pool.acquire() as conn:
        rows = await conn.fetchval(
            "SELECT count(*) FROM bid_events WHERE campaign_id = $1 AND event_type = 'bid' AND bid_id = ANY($2::text[])",
            camp, bid_ids)
        bids = await conn.fetchval("SELECT coalesce(sum(bids), 0) FROM stats_hourly WHERE campaign_id = $1", camp)
        inbox = await conn.fetchval("SELECT count(*) FROM rtb_events_inbox WHERE stream_id = ANY($1::text[])", src_ids)
    return int(rows), int(bids), int(inbox)


async def _cursor(pool):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT last_id FROM rtb_events_cursor WHERE stream = $1", ec.STREAM)


async def _setup(n, tag):
    """n событий в основном стриме под уникальными stream id, затем карантин -> dead-stream."""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
    camp = uuid.uuid4()
    base = 10**12 + uuid.uuid4().int % 10**11
    bid_ids = [f"{tag}-{i}" for i in range(n)]
    src_ids = [f"{base + i}-0" for i in range(n)]
    for sid, bid in zip(src_ids, bid_ids):
        await r.xadd(ec.STREAM, _fields(camp, bid), id=sid)
    entries = await r.xrange(ec.STREAM)
    await ec._quarantine(r, entries)
    assert await r.xlen(ec.DEAD_STREAM) == n
    return r, camp, bid_ids, src_ids, entries


def test_replay_writes_once_and_keeps_cursor():
    async def main():
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=4)
        try:
            r, camp, bid_ids, src_ids, _ = await _setup(3, uuid.uuid4().hex[:8])
            cursor_before = await _cursor(pool)

            stats = await replay_dead(r, pool)
            assert stats["replayed"] == 3 and stats["failed"] == 0 and stats["invalid"] == 0
            assert await _counts(pool, camp, bid_ids, src_ids) == (3, 3, 3)
            assert await r.xlen(ec.DEAD_STREAM) == 0
            assert await _cursor(pool) == cursor_before          # last_id=None: курсор не двигается
        finally:
            await pool.close()

    asyncio.run(main())


def test_replay_is_idempotent_and_never_double_counts_bids():
    async def main():
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=4)
        try:
            r, camp, bid_ids, src_ids, entries = await _setup(3, uuid.uuid4().hex[:8])
            await replay_dead(r, pool)
            assert await _counts(pool, camp, bid_ids, src_ids) == (3, 3, 3)

            # 1) те же события снова в dead под теми же _src_id (XDEL не дошёл): inbox.
            for sid, f in entries:
                await r.xadd(ec.DEAD_STREAM, {**f, "_src_id": sid})
            s = await replay_dead(r, pool)
            assert s["replayed"] == 0 and s["skipped_duplicate"] == 3
            assert await _counts(pool, camp, bid_ids, src_ids) == (3, 3, 3)

            # 2) те же bid_id под НОВЫМ stream id: inbox не поймает, ловит проверка bid_events.
            for i, (_sid, f) in enumerate(entries):
                await r.xadd(ec.DEAD_STREAM, {**f, "_src_id": f"{10**13 + uuid.uuid4().int % 10**11}-{i}"})
            s = await replay_dead(r, pool)
            assert s["replayed"] == 0 and s["skipped_duplicate"] == 3
            assert await _counts(pool, camp, bid_ids, src_ids) == (3, 3, 3)
        finally:
            await pool.close()

    asyncio.run(main())


def test_replay_skips_events_the_consumer_already_wrote():
    async def main():
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=4)
        try:
            r, camp, bid_ids, src_ids, entries = await _setup(4, uuid.uuid4().hex[:8])
            # Consumer успел записать первые два (напр. после восстановления БД), остальные нет.
            items = [(sid, ec.normalize(f)) for sid, f in entries[:2]]
            assert await ec.persist_batch(pool, items, last_id=None) == 2
            assert await _counts(pool, camp, bid_ids, src_ids) == (2, 2, 2)

            s = await replay_dead(r, pool)
            assert s["replayed"] == 2 and s["skipped_duplicate"] == 2
            assert await _counts(pool, camp, bid_ids, src_ids) == (4, 4, 4)
        finally:
            await pool.close()

    asyncio.run(main())


def test_two_concurrent_replays_do_not_double_count():
    async def main():
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=6)
        try:
            r, camp, bid_ids, src_ids, _ = await _setup(20, uuid.uuid4().hex[:8])
            a, b = await asyncio.gather(replay_dead(r, pool), replay_dead(r, pool))
            assert a["failed"] == 0 and b["failed"] == 0
            assert await _counts(pool, camp, bid_ids, src_ids) == (20, 20, 20)
            assert await r.xlen(ec.DEAD_STREAM) == 0
        finally:
            await pool.close()

    asyncio.run(main())
