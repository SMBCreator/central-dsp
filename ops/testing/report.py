"""Единая модель результатов проверок и коды выхода (как у ops/preprod_check.sh)."""
import json
from dataclasses import dataclass, field, asdict

PASS, FAIL, NOT_TESTED, CONFIG = "PASS", "FAIL", "NOT TESTED", "CONFIG"
EXIT_CODES = {PASS: 0, FAIL: 1, CONFIG: 2, NOT_TESTED: 3}


@dataclass
class Result:
    id: str
    status: str
    detail: str = ""
    evidence: dict = field(default_factory=dict)


def overall(results):
    """CONFIG > FAIL > NOT TESTED > PASS. Пустой список = NOT TESTED."""
    statuses = {r.status for r in results}
    for s in (CONFIG, FAIL, NOT_TESTED):
        if s in statuses:
            return s
    return PASS if statuses else NOT_TESTED


def dump(results, path, meta):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": [asdict(r) for r in results]}, f, ensure_ascii=False, indent=2)
