#!/usr/bin/env python3
"""ENV-01..ENV-05: изоляция тестового стенда (раздел 0 плана аудита).

Чистые функции проверяют конфигурацию стенда и возвращают Result; CLI собирает вход
из артефактов стенда и пишет JSON-отчёт. Значения секретов НЕ печатаются и в отчёт не
попадают: только имена переменных и флаги «задана/пуста».

  ENV-01  отдельная БД, Redis, volumes, сеть и имя compose-проекта (по `docker compose config --format json`)
  ENV-02  секреты стенда синтетические: помечены not-a-secret, различны, длина >= 32, не плейсхолдеры .env.example
  ENV-03  все сущности в БД стенда несут run_id (имена/email), чужих нет (нужен --dsn стенда)
  ENV-04  нет production-ключей ОРД, SMTP, платежей, webhook в окружении контейнеров (по именам)
  ENV-05  отчёт содержит commit SHA и digest образов (meta.json)

    python ops/testing/env_check.py --compose-json /tmp/cfg.json --env-file ops/tests/stand.env \\
        --example-env .env.example --container-env /tmp/backend.env.flags \\
        --repo-root . --run-id ci123 --dsn postgresql://… --json-out /tmp/stand-reports/env.json

Exit: как run_suite.py (0 PASS, 1 FAIL, 2 CONFIG, 3 NOT TESTED).
"""
import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from report import CONFIG, EXIT_CODES, FAIL, NOT_TESTED, PASS, Result, dump, overall  # noqa: E402

PROJECT_PREFIX = "centraldsp-ci-"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
SECRET_NAME = re.compile(r"(SECRET|TOKEN|PASSWORD|API_KEY)$")
# Имена переменных внешних интеграций: в окружении стенда должны быть НЕ заданы.
EXTERNAL_INTEGRATION = re.compile(
    r"^(ORD_OZON_API_KEY|SMTP_(HOST|USER|PASSWORD)|AI_GATEWAY_API_KEY|ALERT_WEBHOOK_SECRET|SENTRY_DSN)$"
    r"|STRIPE|YOOKASSA|PAYMENT|WEBHOOK_URL"
)


def parse_env(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def check_env01(cfg, repo_root=None):
    """Изоляция ресурсов compose-проекта стенда."""
    bad = []
    name = cfg.get("name", "")
    if not name.startswith(PROJECT_PREFIX):
        bad.append(f"имя проекта {name!r} не начинается с {PROJECT_PREFIX!r}")
    for key, v in (cfg.get("volumes") or {}).items():
        if not str(v.get("name", "")).startswith(name + "_"):
            bad.append(f"volume {key}: имя {v.get('name')!r} вне проекта")
    for key, n in (cfg.get("networks") or {}).items():
        if not str(n.get("name", "")).startswith(name + "-"):
            bad.append(f"сеть {key}: имя {n.get('name')!r} вне проекта")
        if n.get("external"):
            bad.append(f"сеть {key}: external (общая с другим стеком)")
    for key, v in (cfg.get("volumes") or {}).items():
        if v.get("external"):
            bad.append(f"volume {key}: external (общий с другим стеком)")
    services = cfg.get("services") or {}
    pg = (services.get("postgres") or {}).get("environment") or {}
    db = pg.get("POSTGRES_DB", "")
    if db in ("", "centraldsp") or not ("stand" in db or db.endswith("_ci") or "_ci_" in db):
        bad.append(f"БД {db!r}: имя не похоже на стендовую (ожидается stand/_ci) или совпадает с рабочей centraldsp")
    for sname, svc in services.items():
        if "container_name" in svc:
            bad.append(f"{sname}: container_name (общий с другими проектами, ломает --scale)")
        for p in svc.get("ports") or []:
            if p.get("host_ip") not in LOOPBACK:
                bad.append(f"{sname}: порт {p.get('published')} опубликован не на loopback ({p.get('host_ip')!r})")
        for vol in svc.get("volumes") or []:
            if vol.get("type") == "bind":
                bad.append(f"{sname}: bind-mount {vol.get('source')!r} (стенд должен работать с кодом из образа)")
    if repo_root is not None and (Path(repo_root) / ".env").exists():
        bad.append(".env рабочего окружения присутствует в checkout")
    if bad:
        return Result("ENV-01", FAIL, "изоляция нарушена: " + "; ".join(bad), {"violations": bad})
    return Result("ENV-01", PASS,
                  f"проект {name}: все volumes/сети с префиксом проекта, БД {db!r}, порты только loopback, "
                  "bind-mount и container_name нет, .env отсутствует",
                  {"project": name, "database": db, "volumes": sorted((cfg.get('volumes') or {}))})


def check_env02(stand_env, example_env_text=""):
    """Секреты стенда синтетические. Доказывает ТОЛЬКО свойства значений стенда (не наличие рабочих секретов где-то ещё)."""
    secrets = {k: v for k, v in stand_env.items() if SECRET_NAME.search(k)}
    if not secrets:
        return Result("ENV-02", NOT_TESTED, "в окружении стенда нет переменных-секретов для проверки")
    example = parse_env(example_env_text)
    example_values = {v for v in example.values() if v}
    bad = []
    for k, v in secrets.items():
        if "not-a-secret" not in v:
            bad.append(f"{k}: значение не помечено not-a-secret")
        if len(v) < 32:
            bad.append(f"{k}: короче 32 символов")
        if v in example_values:
            bad.append(f"{k}: совпадает со значением из .env.example")
    values = list(secrets.values())
    if len(set(values)) != len(values):
        bad.append("есть переменные-секреты с одинаковым значением")
    if bad:
        return Result("ENV-02", FAIL, "; ".join(bad), {"checked": sorted(secrets)})
    return Result("ENV-02", PASS,
                  f"{len(secrets)} секретов стенда синтетические (not-a-secret, >= 32, различны, не из .env.example); "
                  "значения не выводятся. Отсутствие рабочих секретов вне стенда этой проверкой не доказывается",
                  {"checked": sorted(secrets)})


def check_env03(rows, run_id):
    """rows: [(таблица, значение имени/email)] всех сущностей БД стенда. Все обязаны нести run_id."""
    if not run_id:
        return Result("ENV-03", NOT_TESTED, "run_id не задан")
    foreign = [(t, v) for t, v in rows if run_id not in str(v)]
    counts = {}
    for t, _ in rows:
        counts[t] = counts.get(t, 0) + 1
    if not rows:
        return Result("ENV-03", NOT_TESTED, "в БД стенда нет сущностей: проверять нечего (засев не выполнен?)")
    if foreign:
        return Result("ENV-03", FAIL, f"сущности без run_id {run_id!r}: {foreign[:5]} (всего {len(foreign)})",
                      {"counts": counts, "foreign": foreign[:20]})
    return Result("ENV-03", PASS,
                  f"все {len(rows)} сущностей БД стенда несут run_id {run_id!r}: {counts}. "
                  "Очистка: эфемерный проект удаляется целиком (`down -v`), проверяется отдельным шагом workflow",
                  {"counts": counts})


def check_env04(container_flags):
    """container_flags: {имя переменной: True если непусто}. Печатаем только имена."""
    bad = sorted(k for k, nonempty in container_flags.items() if nonempty and EXTERNAL_INTEGRATION.search(k))
    if not container_flags:
        return Result("ENV-04", NOT_TESTED, "окружение контейнера не получено")
    if bad:
        return Result("ENV-04", FAIL, f"заданы переменные внешних интеграций: {bad}", {"set": bad})
    return Result("ENV-04", PASS,
                  f"в окружении контейнера ({len(container_flags)} переменных) нет заданных ключей ОРД, SMTP, "
                  "платежей, webhook, AI Gateway, Sentry; APP_ENV=dev -> mock-ОРД. Скрипты стенда ходят только на "
                  "loopback (allowlist LOOPBACK в stand_*.py, проверяется selftest)",
                  {"inspected": len(container_flags)})


def check_env05(meta):
    """Отчёт воспроизводим: commit SHA и digest образов."""
    sha = (meta or {}).get("commit_sha", "")
    images = (meta or {}).get("images") or {}
    bad = []
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        bad.append("нет commit_sha (40 hex)")
    if not images:
        bad.append("нет списка образов")
    for name, digest in images.items():
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(digest)):
            bad.append(f"{name}: нет digest sha256")
    if bad:
        return Result("ENV-05", FAIL, "; ".join(bad), {"meta_keys": sorted(meta or {})})
    return Result("ENV-05", PASS, f"commit {sha[:7]}, образов с digest: {len(images)}", {"commit_sha": sha, "images": images})


async def _collect_rows(dsn):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = []
        for table, col in (("advertisers", "name"), ("campaigns", "name"), ("line_items", "name"),
                           ("creatives", "name"), ("supply_partners", "name"), ("users", "email")):
            for rec in await conn.fetch(f"SELECT {col} AS v FROM {table}"):
                rows.append((table, rec["v"]))
        return rows
    finally:
        await conn.close()


def load_flags(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip() == "set"
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--compose-json")
    p.add_argument("--env-file")
    p.add_argument("--example-env")
    p.add_argument("--container-env", help="строки ИМЯ=set|empty (без значений)")
    p.add_argument("--meta-json")
    p.add_argument("--repo-root")
    p.add_argument("--dsn")
    p.add_argument("--run-id")
    p.add_argument("--json-out")
    a = p.parse_args(argv)
    results = []
    if a.compose_json:
        results.append(check_env01(json.loads(Path(a.compose_json).read_text()), a.repo_root))
    if a.env_file:
        example = Path(a.example_env).read_text() if a.example_env else ""
        results.append(check_env02(parse_env(Path(a.env_file).read_text()), example))
    if a.dsn:
        host = urlsplit(a.dsn).hostname or ""
        db = urlsplit(a.dsn).path
        if host not in LOOPBACK or "stand" not in db:
            print("guard: --dsn должен быть loopback и с 'stand' в имени БД", file=sys.stderr)
            return EXIT_CODES[CONFIG]
        results.append(check_env03(asyncio.run(_collect_rows(a.dsn)), a.run_id))
    if a.container_env:
        results.append(check_env04(load_flags(a.container_env)))
    if a.meta_json:
        results.append(check_env05(json.loads(Path(a.meta_json).read_text())))
    for r in results:
        print(f"{r.status:11} {r.id:7} {r.detail}")
    if a.json_out:
        dump(results, a.json_out, {"run_id": a.run_id, "verdict": overall(results)})
    return EXIT_CODES[overall(results)]


if __name__ == "__main__":
    sys.exit(main())
