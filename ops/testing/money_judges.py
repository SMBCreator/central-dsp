"""Чистые вердикты MON-11..14 без Redis, БД и сети.

Вынесены из stand_events.py, чтобы selftest.py подавал им заведомо плохие данные
(двойное списание, невозвращённый резерв, слишком поздний или ранний TTL) и проверял,
что вердикт умеет быть False. Иначе зелёный отчёт стенда ничего не доказывает.
"""
from decimal import Decimal

EPS = Decimal("0.000001")
RESERVE_TTL_S = 90          # bidder-go DefaultReserveTTL (redisx.go), в стенде не переопределяется
SWEEP_TICK_S = 5            # тик sweeper'а резервов (cmd/bidder/main.go)
TTL_TOLERANCE_S = 3         # допуск на округление unix-секунд и задержку между ставкой и чтением ZSET


def same_money(a, b, eps=EPS):
    return abs(Decimal(a) - Decimal(b)) < eps


def judge_loss_release(*, reserve, res0, res_bid, res_after, av0, av_after, pending_after, spend_n):
    """MON-11: резерв взят ровно на цену ставки и после повторных loss возвращён ровно один раз:
    reserved и avail как до ставки, бид не в pending:bids, списаний нет."""
    return (same_money(res_bid - res0, reserve) and same_money(res_after, res0)
            and same_money(av_after, av0) and not pending_after and spend_n == 0)


def judge_loss_control(*, reserve, res0, res_bid, pending_bid):
    """Контроль MON-11: без loss резерв удерживается и бид в pending:bids. Если контроль не видит
    удержания, «резерв вернулся» в MON-11 ничего не доказывает."""
    return same_money(res_bid - res0, reserve) and bool(pending_bid)


def judge_race(*, spends, res0, res1, avail_delta, ledger_delta):
    """MON-14: ни один бид не списан дважды, резерв вернулся, падение avail равно списанному по ledger.
    spends: {bid_id: (число списаний, сумма)}."""
    multi = [b for b, (n, _s) in spends.items() if n > 1]
    return not multi and same_money(res1, res0) and same_money(avail_delta, ledger_delta)


def judge_ttl_release(*, ttl_set, released_in, pending_after, expired_metric_delta):
    """MON-12: дедлайн в pending:bids выставлен на TTL (90 с), резерв снят не позже TTL + тик sweeper'а
    + допуск, бид вышел из pending:bids. expired_metric_delta: прирост bidder_reserve_expired_total
    по репликам (None, если /metrics недоступен: тогда не требуется)."""
    if ttl_set is None or abs(ttl_set - RESERVE_TTL_S) > TTL_TOLERANCE_S:
        return False
    if pending_after or released_in > RESERVE_TTL_S + SWEEP_TICK_S + 25:
        return False
    return expired_metric_delta is None or expired_metric_delta >= 1


def judge_late_win(*, spend, cost, res0, res1, avail_delta, ledger_delta):
    """MON-13 (политика: поставленный показ оплачивается): поздний win после снятия резерва даёт ровно
    одно списание на цену ставки по ledger, резерв не уходит в минус и не меняется, avail падает на то же."""
    n, s = spend
    return (n == 1 and same_money(s, cost) and same_money(res1, res0) and Decimal(res1) >= 0
            and same_money(avail_delta, ledger_delta) and same_money(ledger_delta, cost))
