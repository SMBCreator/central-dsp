"""Tests for events_consumer (Go bidder Redis Stream -> bid_events/stats_hourly).

Redis — fakeredis; Postgres — минимальный fake pool, который записывает SQL и
параметры. Проверяем: нормализацию полей стрима, агрегацию bids по часу,
at-least-once (XACK только после записи), пропуск невалидных событий.
Конвенция репо: asyncio.run, без pytest-asyncio.
"""
import asyncio
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import fakeredis.aioredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import events_consumer as ec  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_db_episodes():
    getattr(ec, "_db_episodes", {}).clear()   # до F-17 атрибута нет
    yield
    getattr(ec, "_db_episodes", {}).clear()


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Conn:
    """Минимальный asyncpg-conn: журнал SQL + эмуляция inbox (ON CONFLICT DO NOTHING
    RETURNING) поверх множества seen, чтобы дедуп проверялся без Postgres."""

    def __init__(self, log, seen: set, fail_after_inbox: bool = False):
        self.log = log
        self.seen = seen
        self.fail_after_inbox = fail_after_inbox
        self.cursor = None

    def transaction(self):
        return _Tx()

    async def fetch(self, sql, *args):
        assert "rtb_events_inbox" in sql
        fresh = [sid for sid in args[0] if sid not in self.seen]
        self.seen.update(fresh)
        self.log.append(("INSERT INTO rtb_events_inbox", fresh))
        if self.fail_after_inbox:
            self.seen.difference_update(fresh)   # транзакция откатилась
            raise RuntimeError("pg failed mid-transaction")
        return [{"stream_id": s} for s in fresh]

    async def execute(self, sql, *args):
        self.log.append((sql.strip().split("\n")[0], list(args)))
        if "rtb_events_cursor" in sql:
            self.cursor = args[1]

    async def executemany(self, sql, args):
        self.log.append((sql.strip().split("\n")[0], list(args)))


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *a):
        return False


class FakePool:
    def __init__(self, fail_after_inbox: bool = False):
        self.log = []
        self.seen: set[str] = set()
        self._conn = _Conn(self.log, self.seen, fail_after_inbox)

    def acquire(self):
        return _Acquire(self._conn)

    async def fetchval(self, *a, **k):
        return self._conn.cursor

    async def execute(self, *a, **k):
        return None

    # --- helpers для assert-ов ---
    def inserted_rows(self):
        return [r for sql, args in self.log if "INSERT INTO bid_events" in sql for r in args]

    def bids_bumped(self):
        return sum(b[-1] for sql, args in self.log if "INSERT INTO stats_hourly" in sql for b in args)


def _bid_fields(**over):
    base = {
        "type": "bid", "bid_id": "b1", "imp_id": "1",
        "campaign_id": "11111111-1111-1111-1111-111111111111",
        "line_item_id": "", "creative_id": "22222222-2222-2222-2222-222222222222",
        "supply_partner_id": "33333333-3333-3333-3333-333333333333",
        "price": "45.5000", "bidfloor": "30.0000", "device_type": "mobile",
        "geo_country": "RU", "geo_region": "MOW", "geo_city": "Moscow",
        "ad_type": "banner", "domain": "Example.COM", "bundle": "", "publisher_id": "pub-7",
        "tagid": "slot-1", "os": "android", "browser": "chrome", "is_test": "0",
        "ts": "1757000000",
    }
    base.update(over)
    return base


def test_normalize_bid_maps_types():
    row = ec.normalize(_bid_fields())
    assert row["event_type"] == "bid"
    assert row["price"] == Decimal("45.5000")
    assert row["bidfloor"] == Decimal("30.0000")
    assert row["domain"] == "example.com"           # lower + strip
    assert row["line_item_id"] is None              # "" -> NULL for UUID column
    assert row["bundle"] is None
    assert row["tagid"] == "slot-1"
    assert row["is_test"] is False
    assert row["created_at"] == datetime.fromtimestamp(1757000000, tz=timezone.utc)


def test_normalize_loss_keeps_reason_and_mtw():
    row = ec.normalize(_bid_fields(type="loss", loss_reason="102", min_to_win="52.1"))
    assert row["event_type"] == "loss"
    assert row["loss_reason"] == "102"
    assert row["min_to_win"] == Decimal("52.1")


def test_normalize_pctr_decision_log():
    # Go-биддер шлёт pctr только когда модель повлияла на цену (R-03, Часть B);
    # отсутствие/мусор/значение вне (0,1) -> NULL, а не падение батча.
    assert ec.normalize(_bid_fields())["pctr"] is None
    assert ec.normalize(_bid_fields(pctr="0.036032"))["pctr"] == 0.036032
    assert ec.normalize(_bid_fields(pctr=""))["pctr"] is None
    assert ec.normalize(_bid_fields(pctr="nan?"))["pctr"] is None
    assert ec.normalize(_bid_fields(pctr="1.5"))["pctr"] is None
    assert "pctr" in ec._INSERT_COLS and ec._INSERT_SQL.count("$") == len(ec._INSERT_COLS)


def test_normalize_rejects_unknown_or_empty():
    assert ec.normalize({"type": "win", "bid_id": "x"}) is None
    assert ec.normalize(_bid_fields(bid_id="")) is None
    assert ec.normalize({}) is None


def test_aggregate_bids_by_hour_and_key_skips_test_and_loss():
    rows = [
        ec.normalize(_bid_fields(bid_id="a", ts="1757000000")),
        ec.normalize(_bid_fields(bid_id="b", ts="1757000100")),       # same hour
        ec.normalize(_bid_fields(bid_id="c", ts="1757003700")),       # next hour
        ec.normalize(_bid_fields(bid_id="d", is_test="1")),           # test: excluded
        ec.normalize(_bid_fields(bid_id="e", type="loss")),           # loss: excluded
    ]
    agg = ec.aggregate_bids(rows)
    counts = sorted(n for *_, n in agg)
    assert counts == [1, 2]
    hours = {k[0] for k in agg}
    assert all(h.minute == 0 and h.second == 0 for h in hours)


def test_process_once_persists_then_acks():
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        pool = FakePool()
        await r.xadd(ec.STREAM, _bid_fields(bid_id="a"))
        await r.xadd(ec.STREAM, _bid_fields(bid_id="b", type="loss", loss_reason="1"))
        await r.xadd(ec.STREAM, {"type": "garbage"})   # invalid -> skipped but acked
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)

        n, last = await ec.process_once(r, pool, from_id=">")
        assert n == 3 and last is not None

        # bid_events insert got 2 valid rows; stats_hourly bump got 1 key (only the bid)
        assert len(pool.inserted_rows()) == 2
        assert pool.bids_bumped() == 1
        # курсор записан в той же транзакции, что и данные
        assert pool._conn.cursor == last

        # everything acked -> no pending
        pending = await r.xpending(ec.STREAM, ec.GROUP)
        assert pending["pending"] == 0

        # nothing more to read
        n2, _ = await ec.process_once(r, pool, from_id=">")
        assert n2 == 0

    asyncio.run(run())


def test_process_once_does_not_ack_on_db_failure():
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)

        class BrokenPool(FakePool):
            def acquire(self):
                raise RuntimeError("pg down")

        await r.xadd(ec.STREAM, _bid_fields(bid_id="a"))
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        with pytest.raises(RuntimeError):
            await ec.process_once(r, BrokenPool(), from_id=">")
        pending = await r.xpending(ec.STREAM, ec.GROUP)
        assert pending["pending"] == 1   # остаётся в PEL -> будет перечитано с id "0"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Audit E-03: сценарии из отчёта (PG down->up, смена consumer, replay после
# потери ACK, poison event, bootstrap с «0»).
# ---------------------------------------------------------------------------

def test_e03_pg_down_then_up_replays_pending_before_new():
    """PG down при «>» -> событие в PEL; после восстановления чтение «0»
    записывает его, и только потом «>» отдаёт новые. Раньше: new_read=0, pending=1."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="a"))

        class BrokenPool(FakePool):
            def acquire(self):
                raise RuntimeError("pg down")

        with pytest.raises(RuntimeError):
            await ec.process_once(r, BrokenPool(), from_id=">")
        await r.xadd(ec.STREAM, _bid_fields(bid_id="b"))   # новое пришло, пока PG лежал

        pool = FakePool()
        n_pending, _ = await ec.process_once(r, pool, from_id="0")   # как run_forever после ошибки
        assert n_pending == 1
        n_new, _ = await ec.process_once(r, pool, from_id=">")
        assert n_new == 1
        assert sorted(row[1] for row in pool.inserted_rows()) == ["a", "b"]
        assert pool.bids_bumped() == 2
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 0

    asyncio.run(run())


def test_e03_replay_after_lost_ack_does_not_double_count():
    """Crash после COMMIT до XACK: батч перечитывается, inbox отбрасывает
    уже вставленные stream id -> bids не задваиваются. Раньше: counted_bids=2."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="a"))
        pool = FakePool()

        class NoAckRedis:
            """Redis, у которого XACK «не дошёл» (процесс умер после COMMIT)."""
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return getattr(self.inner, name)

            async def xack(self, *a, **k):
                raise ConnectionError("died before ack")

        with pytest.raises(ConnectionError):
            await ec.process_once(NoAckRedis(r), pool, from_id=">")
        assert pool.bids_bumped() == 1          # COMMIT прошёл
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 1

        # Рестарт: перечитываем pending «0».
        n, _ = await ec.process_once(r, pool, from_id="0")
        assert n == 1                            # событие обработано и подтверждено
        assert len(pool.inserted_rows()) == 1    # но НЕ вставлено второй раз
        assert pool.bids_bumped() == 1           # и bids не задвоились
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 0

    asyncio.run(run())


def test_e03_new_hostname_claims_stale_pending(monkeypatch):
    """Контейнер перезапущен с другим HOSTNAME: pending старого consumer-а
    забирается через XAUTOCLAIM. Раньше: pending_read=0 навсегда."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="a"))
        await r.xadd(ec.STREAM, _bid_fields(bid_id="b"))

        # Старый consumer прочитал и умер, не подтвердив.
        monkeypatch.setattr(ec, "CONSUMER", "backend-old")
        class BrokenPool(FakePool):
            def acquire(self):
                raise RuntimeError("pg down")
        with pytest.raises(RuntimeError):
            await ec.process_once(r, BrokenPool(), from_id=">")

        # Новый consumer: свой pending пуст, «>» пуст — без claim события зависли бы.
        monkeypatch.setattr(ec, "CONSUMER", "backend-new")
        monkeypatch.setattr(ec, "CLAIM_IDLE_MS", 0)
        pool = FakePool()
        assert (await ec.process_once(r, pool, from_id="0"))[0] == 0
        assert (await ec.process_once(r, pool, from_id=">"))[0] == 0

        claimed = await ec.claim_stale(r, pool)
        assert claimed == 2
        assert sorted(row[1] for row in pool.inserted_rows()) == ["a", "b"]
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 0

    asyncio.run(run())


def test_e03_poison_event_quarantined_after_max_deliveries(monkeypatch):
    """Событие, на котором запись падает MAX_DELIVERIES раз, уходит в dead-stream
    и подтверждается; поток не блокируется."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        poison_id = await r.xadd(ec.STREAM, _bid_fields(bid_id="poison"))
        monkeypatch.setattr(ec, "MAX_DELIVERIES", 3)

        broken = FakePool(fail_after_inbox=True)
        # доставка 1 через «>», затем 2 перечитывания «0» с ошибкой -> times_delivered=3
        with pytest.raises(RuntimeError):
            await ec.process_once(r, broken, from_id=">")
        with pytest.raises(RuntimeError):
            await ec.process_once(r, broken, from_id="0")
        # Третье чтение: доставок уже >= MAX -> карантин ВМЕСТО попытки записи.
        n, _ = await ec.process_once(r, broken, from_id="0")
        assert n == 0
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 0
        dead = await r.xrange(ec.DEAD_STREAM)
        assert len(dead) == 1 and dead[0][1]["_src_id"] == poison_id
        assert dead[0][1]["bid_id"] == "poison"

        # Здоровое событие после этого идёт как обычно.
        await r.xadd(ec.STREAM, _bid_fields(bid_id="ok"))
        good = FakePool()
        assert (await ec.process_once(r, good, from_id=">"))[0] == 1
        assert [row[1] for row in good.inserted_rows()] == ["ok"]

    asyncio.run(run())


def test_e03_bootstrap_reads_existing_stream_not_only_new():
    """Первая группа стартует с «0»: то, что Go уже сложил в стрим до старта
    backend-а, не теряется. Раньше старт был с «$»."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="before-start"))
        pool = FakePool()
        await ec._ensure_group(r, pool)
        await ec._ensure_group(r, pool)            # BUSYGROUP -> идемпотентно
        n, _ = await ec.process_once(r, pool, from_id=">")
        assert n == 1 and [row[1] for row in pool.inserted_rows()] == ["before-start"]

    asyncio.run(run())


def test_e03_group_recreated_from_db_cursor():
    """Redis пересоздан (группа потеряна), но курсор в БД есть: группа стартует
    с него и не перечитывает то, что уже в БД."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        id1 = await r.xadd(ec.STREAM, _bid_fields(bid_id="old"))
        await r.xadd(ec.STREAM, _bid_fields(bid_id="new"))
        pool = FakePool()
        pool._conn.cursor = id1                    # «БД помнит, что old записан»
        await ec._ensure_group(r, pool)
        n, _ = await ec.process_once(r, pool, from_id=">")
        assert n == 1 and [row[1] for row in pool.inserted_rows()] == ["new"]

    asyncio.run(run())


def test_e03_refresh_gauges_sets_length_pending_lag():
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        for i in range(3):
            await r.xadd(ec.STREAM, _bid_fields(bid_id=str(i)))
        await r.xreadgroup(ec.GROUP, ec.CONSUMER, {ec.STREAM: ">"}, count=1)

        seen = {}
        class Obs:
            def set_gauge(self, name, value):
                seen[name] = value
        await ec.refresh_gauges(r, Obs())
        assert seen["rtb_events_stream_length"] == 3
        assert seen["rtb_events_pending"] == 1
        assert seen["rtb_events_lag"] == 2

    asyncio.run(run())


def test_run_forever_starts_and_marks_ok(monkeypatch):
    """Регрессия O-05: run_forever должен пройти импорты, создать группу и
    отметить успешную итерацию (_last_ok_at) — раньше падал ImportError на
    первой строке, и consumer никогда не работал."""
    import cache
    import db

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pool = FakePool()
    monkeypatch.setattr(cache, "get_redis", lambda: r)

    async def _pool():
        return pool

    monkeypatch.setattr(db, "get_pool", _pool)
    monkeypatch.setattr(ec, "BLOCK_MS", 10)
    monkeypatch.setattr(ec, "_last_ok_at", None)

    # fakeredis не блокируется на XREADGROUP BLOCK и не уступает event loop —
    # без явного sleep(0) цикл consumer'а не даст тесту проверить состояние.
    real_process_once = ec.process_once

    async def yielding_process_once(*a, **k):
        await asyncio.sleep(0)
        return await real_process_once(*a, **k)

    monkeypatch.setattr(ec, "process_once", yielding_process_once)

    async def run():
        await r.xadd(ec.STREAM, _bid_fields(bid_id="z"))
        stop = asyncio.Event()
        task = asyncio.create_task(ec.run_forever(stop))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if ec._last_ok_at is not None and pool.inserted_rows():
                break
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert ec._last_ok_at is not None, "consumer never completed an iteration"
        assert len(pool.inserted_rows()) == 1
        assert task.exception() is None if not task.cancelled() else True

    asyncio.run(run())


def test_task_death_is_logged_and_counted(caplog):
    import obs_metrics

    obs_metrics.reset_for_tests()

    async def boom():
        raise RuntimeError("consumer exploded")

    async def run():
        t = asyncio.create_task(boom())
        try:
            await t
        except RuntimeError:
            pass
        ec._on_task_done(t)

    with caplog.at_level("ERROR", logger="events_consumer"):
        asyncio.run(run())
    assert any("events consumer task died" in rec.message for rec in caplog.records)
    assert 'rtb_events_consumer_errors_total 1' in obs_metrics.render_prometheus()
    obs_metrics.reset_for_tests()


# ---------------------------------------------------------------------------
# F-14: БД недоступна дольше окна MAX_DELIVERIES != ядовитые события.
# ---------------------------------------------------------------------------

class _DbDownError(ConnectionError):
    """Как asyncpg.PostgresConnectionError / OSError при остановленной БД."""


class _DownPool(FakePool):
    def acquire(self):
        raise _DbDownError("connection refused")

    async def fetchval(self, *a, **k):
        raise _DbDownError("connection refused")


def test_f14_classifier_separates_db_down_from_bad_data():
    import asyncpg

    assert ec.is_db_unavailable(ConnectionRefusedError())
    assert ec.is_db_unavailable(asyncio.TimeoutError())
    assert ec.is_db_unavailable(asyncpg.PostgresConnectionError("x"))
    assert ec.is_db_unavailable(asyncpg.InterfaceError("connection is closed"))
    wrapped = RuntimeError("wrap")
    wrapped.__cause__ = OSError("down")
    assert ec.is_db_unavailable(wrapped)
    assert not ec.is_db_unavailable(asyncpg.DataError("bad"))
    assert not ec.is_db_unavailable(asyncpg.UniqueViolationError("dup"))
    assert not ec.is_db_unavailable(RuntimeError("pg failed mid-transaction"))


def test_f14_db_outage_longer_than_window_loses_no_events(monkeypatch):
    """Было: каждая итерация перечитывала pending -> times_delivered >= MAX ->
    все события в dead-stream. Стало: БД лежит 20 итераций, dead пуст, pending цел,
    после восстановления всё записано без дублей."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        for i in range(60):
            await r.xadd(ec.STREAM, _bid_fields(bid_id=f"b{i}"))
        monkeypatch.setattr(ec, "MAX_DELIVERIES", 3)
        down, stop = _DownPool(), asyncio.Event()
        sleeps = []

        async def fake_sleep(d):
            sleeps.append(d)
            if len(sleeps) >= 20:
                down.__class__ = FakePool   # БД вернулась

        # Первая доставка падает по недоступности БД.
        with pytest.raises(ec.DBUnavailable):
            await ec.process_once(r, down, from_id=">")
        waited = await ec.wait_for_db(down, stop, sleep=fake_sleep)
        assert waited >= 0 and len(sleeps) == 20
        assert max(sleeps) == ec.DB_BACKOFF_MAX_S          # backoff ограничен
        assert await r.xlen(ec.DEAD_STREAM) == 0
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 60   # не XACK

        pool = FakePool()
        n, _ = await ec.process_once(r, pool, from_id="0")
        assert n == 60
        assert await r.xlen(ec.DEAD_STREAM) == 0
        assert len(pool.inserted_rows()) == 60 and pool.bids_bumped() == 60
        assert (await r.xpending(ec.STREAM, ec.GROUP))["pending"] == 0

    asyncio.run(run())


def test_f14_run_forever_survives_db_outage(monkeypatch):
    """Интеграция цикла: DBUnavailable -> ожидание БД -> pending записан, dead пуст."""
    import types

    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        for i in range(10):
            await r.xadd(ec.STREAM, _bid_fields(bid_id=f"b{i}"))
        monkeypatch.setattr(ec, "BLOCK_MS", 10)
        state = {"up": False, "probes": 0}
        good = FakePool()

        class FlakyPool(FakePool):
            def acquire(self):
                if not state["up"]:
                    raise _DbDownError("refused")
                return good.acquire()

            async def fetchval(self, *a, **k):
                state["probes"] += 1
                if state["probes"] >= 3:
                    state["up"] = True
                if not state["up"]:
                    raise _DbDownError("refused")
                return None

        pool = FlakyPool()
        monkeypatch.setitem(sys.modules, "cache", types.SimpleNamespace(get_redis=lambda: r))

        async def get_pool():
            return pool

        monkeypatch.setitem(sys.modules, "db", types.SimpleNamespace(get_pool=get_pool))
        monkeypatch.setattr(ec, "DB_BACKOFF_MAX_S", 0.01)
        stop = asyncio.Event()
        task = asyncio.create_task(ec.run_forever(stop))
        for _ in range(300):
            await asyncio.sleep(0.02)
            if len(good.inserted_rows()) == 10:
                break
        stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        assert len(good.inserted_rows()) == 10
        assert await r.xlen(ec.DEAD_STREAM) == 0

    asyncio.run(run())


def test_f14_poison_still_quarantined_with_db_ok(monkeypatch):
    """Ошибка данных (не соединение) по-прежнему ведёт в dead-stream после N попыток."""
    async def run():
        import asyncpg

        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        pid = await r.xadd(ec.STREAM, _bid_fields(bid_id="poison"))
        monkeypatch.setattr(ec, "MAX_DELIVERIES", 3)

        class DataErrPool(FakePool):
            def acquire(self):
                raise asyncpg.DataError("invalid input syntax")

        bad = DataErrPool()
        for fid in (">", "0"):
            with pytest.raises(asyncpg.DataError):      # не DBUnavailable
                await ec.process_once(r, bad, from_id=fid)
        assert (await ec.process_once(r, bad, from_id="0"))[0] == 0
        dead = await r.xrange(ec.DEAD_STREAM)
        assert len(dead) == 1 and dead[0][1]["_src_id"] == pid

    asyncio.run(run())


def test_f14_replay_from_dead_is_idempotent_and_no_double_count():
    from ops.replay_dead_events import replay_dead

    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        ids = [await r.xadd(ec.STREAM, _bid_fields(bid_id=f"d{i}")) for i in range(3)]
        entries = await r.xrange(ec.STREAM)
        await ec._quarantine(r, entries)
        assert await r.xlen(ec.DEAD_STREAM) == 3

        pool = FakePool()
        s1 = await replay_dead(r, pool)
        assert s1["replayed"] == 3 and s1["failed"] == 0
        assert sorted(row[1] for row in pool.inserted_rows()) == ["d0", "d1", "d2"]
        assert pool.bids_bumped() == 3
        assert await r.xlen(ec.DEAD_STREAM) == 0

        # Повторное попадание тех же событий в dead (напр. XDEL не дошёл) -> без дублей.
        for i, (sid, f) in enumerate(entries):
            await r.xadd(ec.DEAD_STREAM, {**f, "_src_id": sid})
        s2 = await replay_dead(r, pool)
        assert s2["replayed"] == 0 and s2["skipped_duplicate"] == 3
        assert pool.bids_bumped() == 3 and len(pool.inserted_rows()) == 3
        assert ids  # stream ids preserved as inbox keys
        assert set(pool.seen) == set(ids)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# F-14 follow-up: БД флаппит (несколько коротких эпизодов недоступности подряд).
# ---------------------------------------------------------------------------

async def _flap_until_dead_or(r, down, episodes, start=">"):
    """Эпизод = итерация цикла run_forever: чтение pending (times_delivered +1) -> запись упала
    по недоступности БД -> ожидание БД. Возвращает номер эпизода, на котором событие ушло
    в dead-stream, либо None."""
    from_id = start
    for ep in range(1, episodes + 1):
        try:
            await ec.process_once(r, down, from_id=from_id)
        except ec.DBUnavailable:
            pass
        from_id = "0"
        if await r.xlen(ec.DEAD_STREAM):
            return ep
    return None


def test_f14_flapping_db_does_not_quarantine_a_healthy_event():
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="flap"))
        assert await _flap_until_dead_or(r, _DownPool(), ec.MAX_DELIVERIES + 3) is None
        pool = FakePool()
        n, _ = await ec.process_once(r, pool, from_id="0")
        assert n == 1 and await r.xlen(ec.DEAD_STREAM) == 0

    asyncio.run(run())


def test_f17_flapping_poison_not_caused_by_db_still_dead_after_max_deliveries():
    """Контроль F-17: событие, которое падает НЕ из-за БД, уходит в dead после MAX_DELIVERIES,
    даже если до этого было несколько эпизодов недоступности БД (вычитаются только они)."""
    import asyncpg

    class DataErrPool(FakePool):
        def acquire(self):
            raise asyncpg.DataError("invalid input syntax")

    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        pid = await r.xadd(ec.STREAM, _bid_fields(bid_id="poison"))
        assert await _flap_until_dead_or(r, _DownPool(), 3) is None      # 3 эпизода БД
        attempts = 0
        for _ in range(ec.MAX_DELIVERIES + 2):
            if await r.xlen(ec.DEAD_STREAM):
                break
            try:
                await ec.process_once(r, DataErrPool(), from_id="0")
            except asyncpg.DataError:
                pass
            attempts += 1
        dead = await r.xrange(ec.DEAD_STREAM)
        assert len(dead) == 1 and dead[0][1]["_src_id"] == pid
        assert attempts <= ec.MAX_DELIVERIES            # лишних попыток из-за эпизодов БД нет
        assert pid not in getattr(ec, "_db_episodes", {})            # счётчик очищен после карантина

    asyncio.run(run())


def test_f17_episode_counter_resets_with_process_restart():
    """Счётчик эпизодов в памяти: рестарт процесса обнуляет его (описано в PR)."""
    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        pid = await r.xadd(ec.STREAM, _bid_fields(bid_id="restart"))
        assert await _flap_until_dead_or(r, _DownPool(), ec.MAX_DELIVERIES - 1) is None
        assert ec._db_episodes.get(pid) == ec.MAX_DELIVERIES - 1
        ec._db_episodes.clear()                          # «рестарт»
        # times_delivered в Redis сохранился, эпизоды забыты: ещё один эпизод - и событие в dead.
        assert await _flap_until_dead_or(r, _DownPool(), 1, start="0") == 1
        assert await r.xlen(ec.DEAD_STREAM) == 1

    asyncio.run(run())


def test_f18_query_canceled_is_an_ordinary_failure_not_db_down():
    """QueryCanceledError (statement_timeout) не считается недоступностью БД."""
    import asyncpg

    class CancelPool(FakePool):
        def acquire(self):
            raise asyncpg.QueryCanceledError("canceling statement due to statement timeout")

    async def run():
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        await r.xadd(ec.STREAM, _bid_fields(bid_id="slow"))
        assert not ec.is_db_unavailable(asyncpg.QueryCanceledError("x"))
        with pytest.raises(asyncpg.QueryCanceledError):                 # не DBUnavailable
            await ec.process_once(r, CancelPool(), from_id=">")

    asyncio.run(run())


def test_f18_slow_event_goes_dead_after_max_deliveries_healthy_neighbours_are_written(monkeypatch):
    """Медленное событие (statement_timeout) уходит в dead ровно после MAX_DELIVERIES доставок;
    здоровые события, лежащие после него (другие батчи), не теряются и пишутся."""
    import asyncpg

    class SlowPool(FakePool):
        def acquire(self):
            if any(sid in self.slow_ids for sid in self.current):
                raise asyncpg.QueryCanceledError("canceling statement due to statement timeout")
            return super().acquire()

    async def run():
        monkeypatch.setattr(ec, "BATCH", 1)
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        await r.xgroup_create(ec.STREAM, ec.GROUP, id="0", mkstream=True)
        slow = await r.xadd(ec.STREAM, _bid_fields(bid_id="slow"))
        good_ids = [await r.xadd(ec.STREAM, _bid_fields(bid_id=f"ok{i}")) for i in range(3)]
        pool = SlowPool()
        pool.slow_ids = {slow}
        orig = ec.persist_batch

        async def spy(p, items, last_id=None):
            p.current = [sid for sid, _ in items]
            return await orig(p, items, last_id=last_id)

        monkeypatch.setattr(ec, "persist_batch", spy)
        deliveries = 0
        from_id = ">"
        for _ in range(ec.MAX_DELIVERIES + 10):
            try:
                n, _last = await ec.process_once(r, pool, from_id=from_id)
            except asyncpg.QueryCanceledError:
                deliveries += 1
                from_id = "0"
                continue
            if from_id == "0" and n == 0:
                from_id = ">"        # как run_forever: pending дочитан
            if len(pool.inserted_rows()) == 3:
                break
        dead = await r.xrange(ec.DEAD_STREAM)
        assert [d[1]["_src_id"] for d in dead] == [slow]
        assert deliveries == ec.MAX_DELIVERIES - 1       # последняя доставка ушла в карантин до записи
        assert sorted(row[1] for row in pool.inserted_rows()) == ["ok0", "ok1", "ok2"]
        assert good_ids

    asyncio.run(run())
