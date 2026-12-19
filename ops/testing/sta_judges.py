"""Чистые вердикты STA-02, STA-05, STA-08 без Redis, БД и сети.

Вынесены из stand_stats.py, чтобы selftest.py подавал им заведомо плохие данные
(потерянное событие, дубль, невидимый backlog, смешанные цены) и проверял, что вердикт
умеет быть False. Иначе зелёный отчёт стенда ничего не доказывает.
"""
from collections import Counter
from decimal import Decimal

MONEY_EPS = Decimal("0.000001")
CLIENT_EPS = Decimal("0.0001")      # API округляет spend до 4 знаков (stats_math.present_spend)


def exactly_once(sent_ids, rows_by_id):
    """Потерь 0, дублей 0: каждый отправленный bid_id встречается в bid_events ровно один раз.
    rows_by_id: {bid_id: число строк event_type='bid'}. Возвращает (ok, lost, duplicated, unexpected)."""
    sent = list(sent_ids)
    uniq = Counter(sent)
    lost = [b for b in uniq if rows_by_id.get(b, 0) == 0]
    dup = [b for b in uniq if rows_by_id.get(b, 0) > 1]
    unexpected = [b for b in rows_by_id if b not in uniq]
    ok = not lost and not dup and not unexpected and len(uniq) == len(sent)
    return ok, lost, dup, unexpected


def judge_restart(*, sent_ids, rows_by_id, stats_bids_delta, backlog_seen, min_sent=20):
    """STA-02. Помимо exactly_once: счётчик stats_hourly.bids вырос ровно на число ставок (дубль батча
    задвоил бы его, потеря не довела бы), и перезапуск действительно пришёлся на непустую очередь
    (backlog_seen > 0), иначе «потерь нет» ничего не доказывает. Возвращает (verdict, причина):
    verdict True/False/None (None = нечем судить)."""
    if len(sent_ids) < min_sent:
        return None, f"отправлено {len(sent_ids)} < {min_sent}"
    if backlog_seen <= 0:
        return None, "перезапуск не застал непустую очередь (backlog 0)"
    ok, lost, dup, unexpected = exactly_once(sent_ids, rows_by_id)
    if not ok:
        return False, f"потеряно {len(lost)}, задвоено {len(dup)}, лишних {len(unexpected)}"
    if stats_bids_delta != len(sent_ids):
        return False, f"stats_hourly.bids +{stats_bids_delta} вместо {len(sent_ids)}"
    return True, "потерь 0, дублей 0, счётчик совпал"


def judge_outage(*, sent_ids, rows_by_id, stats_bids_delta, db_was_down, xlen_growth, min_sent=20):
    """STA-05. Контроль простоя: БД в паузе реально была недоступна (db_was_down) и события лежали в стриме
    (xlen_growth >= числу ставок). После восстановления все ставки в bid_events ровно по разу и
    stats_hourly.bids +N: backlog сохранён и обработан полностью."""
    if len(sent_ids) < min_sent:
        return None, f"отправлено {len(sent_ids)} < {min_sent}"
    if not db_was_down:
        return None, "контроль: БД не была недоступна в окне простоя"
    if xlen_growth < len(sent_ids):
        return False, f"backlog не сохранён в Redis: xlen +{xlen_growth} при {len(sent_ids)} ставках"
    ok, lost, dup, unexpected = exactly_once(sent_ids, rows_by_id)
    if not ok:
        return False, f"после восстановления потеряно {len(lost)}, задвоено {len(dup)}, лишних {len(unexpected)}"
    if stats_bids_delta != len(sent_ids):
        return False, f"stats_hourly.bids +{stats_bids_delta} вместо {len(sent_ids)}"
    return True, "backlog сохранён и обработан полностью"


def _same(a, b, eps):
    return abs(Decimal(a) - Decimal(b)) <= eps


def judge_three_way(*, purchase_sim, ledger, net_stats, admin_api, client_api, mult):
    """STA-08. Раздельно: закупка (то, что прислал SSP-sim: сумма clearing/1000), ledger списаний, net в
    stats_hourly, admin видит net, клиент видит net × mult, доход = клиент − закупка = net × (mult − 1).
    Возвращает (ok, список расхождений). Смешение (клиент == закупка при mult > 1) — отдельное расхождение."""
    mult = Decimal(str(mult))
    issues = []
    if not _same(ledger, purchase_sim, MONEY_EPS):
        issues.append(f"ledger {ledger} != закупка SSP-sim {purchase_sim}")
    if not _same(net_stats, purchase_sim, MONEY_EPS):
        issues.append(f"stats_hourly net {net_stats} != закупка SSP-sim {purchase_sim}")
    if not _same(admin_api, net_stats, CLIENT_EPS):
        issues.append(f"admin API {admin_api} != net {net_stats}")
    if not _same(client_api, Decimal(net_stats) * mult, CLIENT_EPS):
        issues.append(f"клиентский расход {client_api} != net {net_stats} x {mult}")
    income = Decimal(client_api) - Decimal(purchase_sim)
    if not _same(income, Decimal(purchase_sim) * (mult - 1), CLIENT_EPS):
        issues.append(f"доход {income} != {Decimal(purchase_sim) * (mult - 1)}")
    if mult > 1 and _same(client_api, admin_api, CLIENT_EPS):
        issues.append("наценка смешана с закупкой: клиент видит ту же сумму, что admin")
    return not issues, issues
