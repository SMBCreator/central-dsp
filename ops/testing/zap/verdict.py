#!/usr/bin/env python3
"""Вердикт ACC-10 по отчёту ZAP baseline и access-логу цели.

Критерий плана: «ZAP baseline без FAIL; маршруты с побочными эффектами исключены».
zap-baseline.py по умолчанию не назначает FAIL ни одному правилу, поэтому порог здесь строже
умолчания: любой алерт High = FAIL; любой Medium вне allowed_findings.txt = FAIL.
Low и Informational считаются и перечисляются.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

LEVELS = {"3": "High", "2": "Medium", "1": "Low", "0": "Informational"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def load_patterns(path: Path) -> list[str]:
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]


def load_allowed(path: Path) -> list[tuple[str, str]]:
    """Строки «правило :: шаблон URL :: причина :: находка» -> (правило, шаблон)."""
    out = []
    for line in load_patterns(path):
        parts = [x.strip() for x in line.split(" :: ")]
        if len(parts) != 4 or not all(parts) or not parts[3].startswith("F-"):
            raise ValueError(f"allowed: нужны правило, URL, причина и находка F-N: {line}")
        out.append((parts[0], parts[1]))
    return out


def read_requests(path: Path) -> list[tuple[str, str, int]]:
    """Строки JSON-лога Caddy (или контрольного сервера) -> (метод, uri, статус)."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line[line.index("{"):])
            out.append((entry["request"]["method"], entry["request"]["uri"], int(entry.get("status", 0))))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def alerts_of(report: dict) -> list[dict]:
    found = []
    for site in report.get("site", []):
        for a in site.get("alerts", []):
            found.append({
                "rule": str(a.get("pluginid")),
                "level": LEVELS[str(a.get("riskcode"))],
                "name": a.get("name") or a.get("alert"),
                "count": len(a.get("instances", [])),
                "urls": [i.get("uri") or "" for i in a.get("instances", [])],
            })
    return found


def uncovered_urls(alert: dict, allowed: list[tuple[str, str]]) -> list[str]:
    rules = [rx for rule, rx in allowed if rule == alert["rule"]]
    urls = alert["urls"] or [""]
    return [u for u in urls if not any(re.fullmatch(rx, u) for rx in rules)]


def evaluate(report, marker, requests, patterns, zap_exit: int, require_ok: list[str], allowed=()) -> dict:
    problems = []
    alerts = alerts_of(report or {})
    counts = {level: sum(1 for a in alerts if a["level"] == level) for level in LEVELS.values()}
    if not report or not report.get("site"):
        problems.append("в отчёте ZAP нет просканированного сайта")
    if zap_exit not in (0, 2):
        problems.append(f"zap-baseline завершился с кодом {zap_exit} (1 = FAIL, 3 = ошибка)")
    if counts["High"]:
        problems.append(f"алерты High: {counts['High']}")
    for alert in alerts:
        if alert["level"] != "Medium":
            continue
        outside = uncovered_urls(alert, list(allowed))
        if outside:
            problems.append(f"Medium не из списка: [{alert['rule']}] {alert['name']}: {outside[:3]}")
        else:
            alert["allowed"] = True
    if not marker:
        problems.append("hook не отработал: нет hook.json")
    else:
        if marker.get("excluded") != patterns:
            problems.append("hook применил не тот список исключений")
        if marker.get("max_alerts_per_rule") != 0:
            problems.append("не снят лимит алертов на правило: часть URL может не попасть в отчёт")
        if str(marker.get("post_form")).lower() != "false":
            problems.append("spider может отправлять формы (post_form)")
        visited = {uri for _, uri, _ in requests}
        missed = [s for s in marker.get("seeds", []) if s not in visited]
        if missed:
            problems.append(f"не посещены стартовые URL: {missed[:5]}")
    if not requests:
        problems.append("access-лог пуст: проверить исключения нечем")
    unsafe = [f"{m} {u}" for m, u, _ in requests if m not in SAFE_METHODS]
    if unsafe:
        problems.append(f"запросы с побочными эффектами по методу: {unsafe[:5]}")
    hit = [u for _, u, _ in requests if any(re.fullmatch(p, u) for p in patterns)]
    if hit:
        problems.append(f"запрошены исключённые маршруты: {hit[:5]}")
    for path in require_ok:
        if not any(u == path and s == 200 for _, u, s in requests):
            problems.append(f"{path} не ответил 200 (сессия не применилась)")
    return {"status": "FAIL" if problems else "PASS", "problems": problems, "counts": counts,
            "requests": len(requests), "alerts": alerts}


def _json_or_none(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--title", required=True)
    p.add_argument("--wrk", type=Path, required=True, help="каталог с report.json и hook.json")
    p.add_argument("--access-log", type=Path, required=True)
    p.add_argument("--excluded", type=Path, required=True)
    p.add_argument("--allowed", type=Path, required=True)
    p.add_argument("--zap-exit", type=int, required=True)
    p.add_argument("--min-urls", action="append", default=[], metavar="RULE:N",
                   help="контроль: правило обязано перечислить не меньше N URL (лимиты ZAP сняты)")
    p.add_argument("--require-ok", action="append", default=[])
    p.add_argument("--expect-fail-rule", action="append", default=[],
                   help="негативный контроль: вердикт обязан быть FAIL с этими правилами High")
    p.add_argument("--must-visit", action="append", default=[])
    p.add_argument("--json-out", type=Path, required=True)
    a = p.parse_args(argv)

    requests = read_requests(a.access_log)
    result = evaluate(_json_or_none(a.wrk / "report.json"), _json_or_none(a.wrk / "hook.json"),
                      requests, load_patterns(a.excluded), a.zap_exit, a.require_ok, load_allowed(a.allowed))
    ok = result["status"] == "PASS"
    if a.expect_fail_rule:
        high = {x["rule"] for x in result["alerts"] if x["level"] == "High"}
        missing = [r for r in a.expect_fail_rule if r not in high]
        visited = {u for _, u, _ in requests}
        missing += [v for v in a.must_visit if v not in visited]
        for spec in a.min_urls:
            rule, _, need = spec.partition(":")
            got = max((len(set(x["urls"])) for x in result["alerts"] if x["rule"] == rule), default=0)
            if got < int(need):
                missing.append(f"{rule}: URL в отчёте {got} < {need}")
        # Новый (не разрешённый) Medium на настоящем ZAP обязан сам по себе давать FAIL.
        if not any(x.startswith("Medium не из списка") for x in result["problems"]):
            missing.append("Medium не из списка не обнаружен")
        # Единственная допустимая причина FAIL контроля - заложенные High: исключения и методы соблюдены.
        other = [x for x in result["problems"] if not x.startswith(("алерты High", "Medium не из списка", "zap-baseline завершился с кодом 1"))]
        ok = result["status"] == "FAIL" and not missing and not other
        result["control"] = {"ok": ok, "missing": missing, "unexpected_problems": other}

    a.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"### {a.title}: {result['status']}" + (f" (контроль {'пройден' if ok else 'ПРОВАЛЕН'})" if a.expect_fail_rule else ""))
    print("\nНаходки по уровням (правил): " + ", ".join(f"{k} {v}" for k, v in result["counts"].items()))
    print(f"Запросов в access-логе: {result['requests']}")
    for problem in result["problems"]:
        print(f"- {problem}")
    for x in sorted(result["alerts"], key=lambda x: list(LEVELS.values()).index(x["level"])):
        note = " (допущено по allowed_findings.txt, находка открыта)" if x.get("allowed") else ""
        print(f"- {x['level']} [{x['rule']}] {x['name']} ({x['count']}): {x['urls'][0] if x['urls'] else '-'}{note}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
