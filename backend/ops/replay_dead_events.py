"""Повторная загрузка событий из rtb:events:dead в bid_events/stats_hourly (F-14).

Запуск (из каталога backend, нужны REDIS_URL и DATABASE_URL):
    python -m ops.replay_dead_events --dry-run
    python -m ops.replay_dead_events --limit 500

Идемпотентность:
  * событие пишется под ИСХОДНЫМ stream id (поле _src_id) через тот же
    persist_batch, что и consumer: rtb_events_inbox ON CONFLICT DO NOTHING.
    Повторный запуск (или событие, уже записанное consumer-ом) не вставляет
    строку и не увеличивает stats_hourly.bids;
  * дополнительно пропускаем событие, если в bid_events уже есть строка с тем
    же (event_type, bid_id): так же событие, переотправленное с новым stream id,
    не задвоится;
  * запись успешна -> запись удаляется из dead-stream; не записалась (данные всё
    ещё плохие) -> остаётся в dead-stream, остальные продолжают.
Курсор rtb_events_cursor не двигаем. Деньги (spend) тут не затрагиваются: из
событий bid/loss считается только знаменатель win-rate (bids).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import events_consumer as ec  # noqa: E402

logger = logging.getLogger("replay_dead_events")

_EXISTS_SQL = "SELECT 1 FROM bid_events WHERE event_type = $1 AND bid_id = $2 LIMIT 1"


def _original_fields(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if not str(k).startswith("_")}


async def replay_dead(redis, pool, *, limit: int = 1000, dry_run: bool = False, delete: bool = True) -> dict[str, int]:
    stats = {"seen": 0, "replayed": 0, "skipped_duplicate": 0, "failed": 0, "invalid": 0}
    entries = await redis.xrange(ec.DEAD_STREAM, min="-", max="+", count=limit)
    for dead_id, fields in entries:
        stats["seen"] += 1
        src_id = fields.get("_src_id")
        row = ec.normalize(_original_fields(fields))
        if not src_id or row is None:
            stats["invalid"] += 1       # остаётся в dead-stream для ручного разбора
            continue
        if dry_run:
            continue
        try:
            if await pool.fetchval(_EXISTS_SQL, row["event_type"], row["bid_id"]):
                stats["skipped_duplicate"] += 1
                inserted = 0
            else:
                inserted = await ec.persist_batch(pool, [(src_id, row)], last_id=None)
                stats["replayed"] += 1 if inserted else 0
                stats["skipped_duplicate"] += 0 if inserted else 1
        except Exception:  # noqa: BLE001
            logger.exception("replay failed for %s (src %s); left in dead-stream", dead_id, src_id)
            stats["failed"] += 1
            continue
        if delete:
            await redis.xdel(ec.DEAD_STREAM, dead_id)
    return stats


async def _amain(args) -> int:
    from cache import get_redis
    from db import get_pool

    stats = await replay_dead(get_redis(), await get_pool(), limit=args.limit, dry_run=args.dry_run, delete=not args.keep)
    print(stats)
    return 1 if stats["failed"] else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--limit", type=int, default=1000)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--keep", action="store_true", help="не удалять успешно возвращённые записи из dead-stream")
    return asyncio.run(_amain(p.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
