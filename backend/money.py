"""Decimal money helpers.

All money amounts inside the platform are `Decimal` quantized to 6 decimal
places (matches NUMERIC(14,6) in Postgres). Floats are accepted only at the
system boundary (OpenRTB JSON, query params) and converted immediately.

Currency is RUB system-wide; bid prices are CPM (per 1000 impressions).
"""
import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import unquote

CURRENCY = os.environ.get("RTB_CURRENCY", "RUB")

_Q6 = Decimal("0.000001")
_THOUSAND = Decimal(1000)

ZERO = Decimal(0)


def money(value) -> Decimal:
    """Convert any numeric input to a 6-dp Decimal. Raises ValueError on junk."""
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            # Convert floats via str() to avoid binary-float artifacts
            # (Decimal(0.1) == 0.1000000000000000055511151231257827)
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"not a money value: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"non-finite money value: {value!r}")
    try:
        return d.quantize(_Q6, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        # >= 1e22 не помещается в 28 цифр контекста с 6 знаками после точки.
        raise ValueError(f"money value out of range: {value!r}") from exc


def parse_money(value, default: Decimal = ZERO) -> Decimal:
    """Lenient boundary parser: junk/None -> default (never raises)."""
    if value is None:
        return default
    try:
        return money(value)
    except ValueError:
        return default


def cpm_to_cost(cpm_price) -> Decimal:
    """CPM price -> cost of a single impression."""
    return (money(cpm_price) / _THOUSAND).quantize(_Q6, rounding=ROUND_HALF_UP)


class InvalidClearingPrice(ValueError):
    """${AUCTION_PRICE} пришёл, но не может быть ценой клиринга (F-9 / MON-07).

    reason: "non_positive" (<= 0, в т.ч. округляется до 0 в 6 знаках),
    "non_finite" (NaN/inf) или "non_numeric" (не число). Callback отклоняется,
    деньги не двигаются.
    """

    def __init__(self, reason: str, reported) -> None:
        super().__init__(f"invalid clearing price ({reason}): {str(reported)[:40]!r}")
        self.reason = reason


def _is_silent(text: str) -> bool:
    """Пустая строка или неподставленный макрос SSP: информации о цене нет.

    Это не мусор: SSP при first price (at=1) может не подставлять цену. Поведение
    (списание по нашей ставке) не меняется до согласования с конкретной SSP.
    """
    if not text:
        return True
    return unquote(text).strip().startswith("${")


def clamp_clearing_price(reported, bid_price, fx_rate: float = 1.0) -> Decimal:
    """Clearing price из ${AUCTION_PRICE}: 0 < price <= our bid price (RUB).

    SSPs substitute ${AUCTION_PRICE} into the win notice; a malicious or buggy
    caller can send anything. Never bill above what we actually bid.

    * нет информации о цене (None, пустая строка, неподставленный макрос) ->
      наша ставка (first-price safe default, MON-09);
    * цена <= 0, NaN/inf или не число -> InvalidClearingPrice: списывать нельзя
      ни по ставке, ни «бесплатно» (F-9, MON-07);
    * иначе цена в валюте ответа * fx_rate (курс бида) -> RUB и clamp к ставке;
      астрономическая цена (в том числе переполнение при умножении на курс) —
      это «выше ставки», а не мусор (MON-08).
    """
    bid = money(bid_price)
    if reported is None:
        return bid
    text = str(reported).strip()
    if _is_silent(text):
        return bid
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise InvalidClearingPrice("non_numeric", reported) from None
    if not value.is_finite():
        raise InvalidClearingPrice("non_finite", reported)
    if value <= ZERO:
        raise InvalidClearingPrice("non_positive", reported)
    try:
        rate = float(fx_rate) if fx_rate else 1.0
        if rate > 0 and rate != 1.0:
            value = value * Decimal(str(rate))
        reported_d = money(value)
    except (ValueError, ArithmeticError):
        return bid  # не помещается в Decimal(14,6) => заведомо выше любой ставки
    if reported_d <= ZERO:
        raise InvalidClearingPrice("non_positive", reported)
    return min(reported_d, bid)
