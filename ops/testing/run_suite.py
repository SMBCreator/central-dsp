#!/usr/bin/env python3
"""Запуск автоматических проверок пре-SSP аудита.

  CENTRALDSP_TEST_MODE=1 python ops/testing/run_suite.py \\
      --base-url https://stage.example.com --allow-host stage.example.com \\
      --endpoint-key KEY --token TOKEN --json-out /tmp/report.json

Защита: без CENTRALDSP_TEST_MODE=1 и без совпадения хоста с --allow-host скрипт не шлёт ни одного запроса.
Все запросы идут с OpenRTB test=1 (без резерва бюджета и списаний). Скрипт ничего не меняет в репозитории,
статусы в docs/audit/pre_ssp_test_audit.md обновляются вручную по JSON-отчёту.

Exit: 0 PASS, 1 FAIL, 2 CONFIG (аргументы/окружение/guard), 3 NOT TESTED.
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402
from scenarios import IMPLEMENTED_IDS, SCENARIOS, Ctx  # noqa: E402

ROW = re.compile(r"^\| ([A-Z]+-\d+) \| (.*?) \| (.*?) \| (.*?) \| (P[012]) \| (\S+) \|\s*$")
DEFAULT_AUDIT = Path(__file__).resolve().parents[2] / "docs" / "audit" / "pre_ssp_test_audit.md"


def audit_ids(path):
    ids = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        m = ROW.match(line)
        if m:
            ids.append((m.group(1), m.group(5)))
    return ids


def scan_for_secrets(paths, secrets_):
    """SSP-09: ни один токен партнёра не встречается в переданных логах/артефактах.
    Совпадения не печатаются (печать токена сама была бы утечкой) — только файл и счётчик."""
    if not paths:
        return Result("SSP-09", NOT_TESTED, "не переданы --scan-file (логи bidder/backend/Caddy, артефакты)")
    hits, scanned = {}, 0
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError as e:
            return Result("SSP-09", CONFIG, f"не читается {path}: {e.strerror}")
        scanned += len(data)
        n = sum(data.count(s.encode()) for s in secrets_)
        if n:
            hits[path] = n
    ev = {"files": len(paths), "bytes": scanned, "hits": hits}
    if hits:
        return Result("SSP-09", FAIL, f"токены найдены: {hits}", ev)
    return Result("SSP-09", PASS, f"0 совпадений {len(secrets_)} токенов в {len(paths)} файлах ({scanned} байт)", ev)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", required=True)
    p.add_argument("--endpoint-key", default="")
    p.add_argument("--token", default=os.environ.get("CDSP_TEST_TOKEN", ""))
    p.add_argument("--allow-host", action="append", default=[], help="разрешённый хост цели (можно несколько)")
    p.add_argument("--run-id", default=time.strftime("%Y%m%d%H%M%S"))
    p.add_argument("--audit-file", default=str(DEFAULT_AUDIT))
    p.add_argument("--json-out")
    p.add_argument("--timeout", type=float, default=5.0)
    p.add_argument("--strict", action="store_true", help="учитывать непокрытые аудитом пункты в итоговом коде выхода")
    p.add_argument("--stand-file", help="JSON от seed_stand.py: партнёры B..E, erid; --endpoint-key/--token по умолчанию из A")
    p.add_argument("--scan-file", action="append", default=[],
                   help="лог/артефакт для SSP-09: в нём не должно быть ни одного токена партнёра (можно несколько)")
    a = p.parse_args(argv)
    stand = {}
    if a.stand_file:
        try:
            stand = json.loads(Path(a.stand_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"не читается --stand-file: {e}", file=sys.stderr)
            return EXIT_CODES["CONFIG"]
        pa = (stand.get("partners") or {}).get("A") or {}
        a.endpoint_key = a.endpoint_key or pa.get("endpoint_key", "")
        a.token = a.token or pa.get("token", "")
    if not a.endpoint_key:
        print("нужен --endpoint-key или --stand-file", file=sys.stderr)
        return EXIT_CODES["CONFIG"]

    if os.environ.get("CENTRALDSP_TEST_MODE") != "1":
        print("guard: задайте CENTRALDSP_TEST_MODE=1 (подтверждение, что цель - тестовое окружение)", file=sys.stderr)
        return EXIT_CODES["CONFIG"]
    host = urlparse(a.base_url).hostname or ""
    if not a.allow_host or host not in a.allow_host:
        print(f"guard: хост {host!r} не входит в --allow-host {a.allow_host}", file=sys.stderr)
        return EXIT_CODES["CONFIG"]
    if not a.token:
        print("нужен --token или переменная CDSP_TEST_TOKEN", file=sys.stderr)
        return EXIT_CODES["CONFIG"]
    if not Path(a.audit_file).is_file():
        print(f"не найден файл аудита: {a.audit_file}", file=sys.stderr)
        return EXIT_CODES["CONFIG"]

    ctx = Ctx(a.base_url, a.endpoint_key, a.token, a.run_id, a.timeout, stand)
    results = []
    for scenario in SCENARIOS:
        results.extend(scenario(ctx))
    secrets_ = {a.token} | {p.get("token", "") for p in (stand.get("partners") or {}).values()}
    results.append(scan_for_secrets(a.scan_file, {s for s in secrets_ if len(s) >= 8}))

    known = dict(audit_ids(a.audit_file))
    unknown = [r.id for r in results if r.id not in known]
    if unknown:
        print(f"ВНИМАНИЕ: ID не найдены в аудите: {unknown}", file=sys.stderr)
    executed = {r.id for r in results if r.id in known}
    not_automated = [Result(i, NOT_TESTED, "автоматизация не реализована") for i in known if i not in executed]

    counts = Counter(r.status for r in results)
    total = len(known)
    print(f"run_id={a.run_id} цель={host}")
    for r in results:
        print(f"  {r.status:<10} {r.id:<8} {r.detail}")
    print(f"выполнено автоматически: {len(executed)} из {total} пунктов аудита; "
          + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    p0 = [i for i, pr in audit_ids(a.audit_file) if pr == "P0"]
    p0_done = [i for i in p0 if i in executed]
    print(f"P0 покрыто автоматикой: {len(p0_done)} из {len(p0)}")

    verdict = overall(results + (not_automated if a.strict else []))
    if a.json_out:
        dump(results + not_automated, a.json_out, {"run_id": a.run_id, "host": host, "verdict": verdict,
                                                   "automated": len(executed), "audit_total": total})
    print(f"ИТОГ: {verdict}")
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
