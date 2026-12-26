"""Вердикты раздела M (SCH-02) и позднего burl (MON-13): чистые функции, selftest подаёт им плохие данные."""
from __future__ import annotations

from decimal import Decimal

_EPS = Decimal("0.000001")


def _same(a, b) -> bool:
    return abs(Decimal(a) - Decimal(b)) < _EPS


def judge_single_run(*, runs_delta: int, executions: int, contenders: int) -> list[str]:
    """SCH-02: один запуск по расписанию -> ровно одно выполнение при двух живых претендентах."""
    problems = []
    if contenders < 2:
        problems.append(f"претендентов на захват {contenders} < 2: гонки не было, доказательства нет")
    if runs_delta != 1:
        problems.append(f"runs_total +{runs_delta}, ожидалось +1")
    if executions != 1:
        problems.append(f"выполнений в журналах реплик {executions}, ожидалось 1")
    return problems


def judge_held_without_scheduler(*, still_pending: bool, expired_events: int, reserve_held, cost) -> list[str]:
    """Контроль: при остановленном scheduler просроченный burl не истекает."""
    problems = []
    if not still_pending:
        problems.append("бид ушёл из pending:burl без scheduler")
    if expired_events:
        problems.append(f"win_expired без scheduler: {expired_events}")
    if not _same(reserve_held, cost):
        problems.append(f"резерв бида {reserve_held}, ожидался {cost}")
    return problems


def judge_expired(*, pending: bool, expired_events: int, spend_n: int, reserve_left) -> list[str]:
    problems = []
    if pending:
        problems.append("бид остался в pending:burl")
    if expired_events != 1:
        problems.append(f"событий win_expired {expired_events}, ожидалось 1")
    if spend_n:
        problems.append(f"списаний без burl {spend_n}")
    if not _same(reserve_left, 0):
        problems.append(f"резерв не освобождён: {reserve_left}")
    return problems


def judge_late_burl(*, codes, late, spend_n: int, spend, cost, billable_late: int, ledger_delta,
                    avail_delta, reserve_left) -> list[str]:
    """Поздний burl: принят, помечен late, ровно одно списание, повтор денег не меняет."""
    problems = []
    if list(codes) != [200, 200]:
        problems.append(f"коды burl {list(codes)}")
    if late is not True:
        problems.append(f"late={late}, ожидалось true")
    if spend_n != 1 or not _same(spend, cost):
        problems.append(f"списаний {spend_n} на {spend}, ожидалось 1 на {cost}")
    if billable_late != 1:
        problems.append(f"событий billable с late {billable_late}, ожидалось 1")
    if not _same(ledger_delta, cost):
        problems.append(f"ledger +{ledger_delta}, ожидалось +{cost}")
    if not _same(avail_delta, -Decimal(cost)):
        problems.append(f"avail {avail_delta}, ожидалось -{cost}")
    if not _same(reserve_left, 0):
        problems.append(f"резерв после позднего burl {reserve_left}, ожидался 0")
    return problems
