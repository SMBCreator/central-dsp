"""Hook для zap-baseline.py (ACC-10): исключения, только GET, стартовые URL.

Файлы лежат в /zap/wrk: excluded_routes.txt, seeds.txt (пути), hook.json (отметка для verdict.py).
zap-baseline проглатывает исключения в hook, поэтому отметка пишется только после всех настроек:
без неё verdict.py считает прогон проваленным.
"""
import json
import time

WRK = "/zap/wrk/"


def _lines(name):
    with open(WRK + name, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]


def zap_access_target(zap, target):
    excluded = _lines("excluded_routes.txt")
    for pattern in excluded:
        result = zap.spider.exclude_from_scan("^https?://[^/]+" + pattern + "$")
        if result != "OK":
            raise RuntimeError("exclude_from_scan %s: %s" % (pattern, result))
    # zap-baseline ставит 10 алертов на правило: новый URL мог бы не попасть в отчёт мимо allowlist.
    result = zap.pscan.set_max_alerts_per_rule(0)
    if result != "OK":
        raise RuntimeError("set_max_alerts_per_rule: %s" % result)
    zap.spider.set_option_post_form(False)
    zap.spider.set_option_process_form(False)
    seeds = _lines("seeds.txt")
    base = target.rstrip("/")
    for path in seeds:
        zap.core.access_url(base + path, followredirects=False)
        time.sleep(0.2)
    with open(WRK + "hook.json", "w", encoding="utf-8") as f:
        json.dump({"excluded": excluded, "seeds": seeds, "post_form": zap.spider.option_post_form,
                   "max_alerts_per_rule": 0}, f)
