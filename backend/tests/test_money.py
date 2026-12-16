"""Unit tests for the Decimal money helpers (no DB required)."""
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from money import clamp_clearing_price, cpm_to_cost, money, parse_money, ZERO


class TestMoney:
    def test_float_artifacts_are_gone(self):
        assert money(0.1) == Decimal("0.1")
        assert money(0.1) + money(0.2) == Decimal("0.3")

    def test_quantized_to_6dp(self):
        assert money("1.23456789") == Decimal("1.234568")

    def test_rejects_junk(self):
        for bad in ("abc", float("nan"), float("inf"), None, [], {}):
            with pytest.raises(ValueError):
                money(bad)

    def test_rejects_values_beyond_decimal_precision(self):
        # MON-08: quantize до 6 знаков переполняет контекст (28 цифр) с 1e22;
        # контракт money() — ValueError, а не decimal.InvalidOperation.
        for bad in ("1e22", "1e308", 1e300, Decimal("9" * 30)):
            with pytest.raises(ValueError):
                money(bad)

    def test_parse_money_lenient(self):
        assert parse_money("1e308") == ZERO
        assert parse_money("junk") == ZERO
        assert parse_money(None, default=Decimal(5)) == Decimal(5)
        assert parse_money("2.5") == Decimal("2.5")


class TestCpmToCost:
    def test_basic(self):
        assert cpm_to_cost(250) == Decimal("0.25")

    def test_sub_kopeck_precision(self):
        # 0.35 RUB CPM -> 0.00035 per impression, exact (would drift in float)
        assert cpm_to_cost("0.35") == Decimal("0.00035")

    def test_thousand_impressions_sum_exactly(self):
        cost = cpm_to_cost("2.37")
        assert sum([cost] * 1000, ZERO) == Decimal("2.37")


class TestClampClearingPrice:
    BID = Decimal("3.5")

    def test_second_price_below_bid_kept(self):
        assert clamp_clearing_price("2.1", self.BID) == Decimal("2.1")

    def test_above_bid_clamped(self):
        # SSP cannot make us pay more than we bid
        assert clamp_clearing_price("999999", self.BID) == self.BID

    def test_astronomical_price_clamped_not_crash(self):
        # MON-08: ${AUCTION_PRICE}=1e22+ раньше давал 500 в /rtb/win и /rtb/burl.
        for huge in ("1e22", "1e308", 1e300):
            assert clamp_clearing_price(huge, self.BID) == self.BID

    def test_missing_falls_back_to_bid(self):
        assert clamp_clearing_price(None, self.BID) == self.BID

    def test_no_price_information_falls_back_to_bid(self):
        # F-9: пустая цена и неподставленный макрос SSP (MON-09) — нет информации о цене,
        # а не ложная цена: поведение first-price не менялось, вопрос к SSP в плане аудита.
        for silent in ("", "   ", "${AUCTION_PRICE}", " ${AUCTION_PRICE} ", "%24%7BAUCTION_PRICE%7D"):
            assert clamp_clearing_price(silent, self.BID) == self.BID, repr(silent)

    @pytest.mark.parametrize("bad", ["0", "0.0", "-0", "-5", "-0.01", 0, -1, 0.0, Decimal("-3"), "1e-9", "0.0000004"])
    def test_non_positive_price_is_rejected(self, bad):
        # F-9 / MON-07: цена <= 0 (в том числе округляющаяся до нуля в 6 знаках) — не «бесплатная победа».
        with pytest.raises(ValueError) as exc:
            clamp_clearing_price(bad, self.BID)
        assert getattr(exc.value, "reason", None) == "non_positive"

    @pytest.mark.parametrize("bad", ["nan", "NaN", "-nan", "inf", "-inf", "Infinity", "-Infinity", float("nan"), float("inf")])
    def test_non_finite_price_is_rejected(self, bad):
        with pytest.raises(ValueError) as exc:
            clamp_clearing_price(bad, self.BID)
        assert getattr(exc.value, "reason", None) == "non_finite"

    @pytest.mark.parametrize("bad", ["abc", "1,5", "0x10", "12abc", "--5", "1.2.3", "price", "null", "undefined"])
    def test_non_numeric_price_is_rejected(self, bad):
        with pytest.raises(ValueError) as exc:
            clamp_clearing_price(bad, self.BID)
        assert getattr(exc.value, "reason", None) == "non_numeric"

    def test_fx_rate_applied_after_validation(self):
        # Цена приходит в валюте ответа; курс бида переводит в RUB, затем clamp к ставке.
        assert clamp_clearing_price("0.02", self.BID, fx_rate=90.0) == Decimal("1.8")
        assert clamp_clearing_price("0.5", self.BID, fx_rate=90.0) == self.BID

    def test_huge_price_with_fx_overflow_is_clamped_not_rejected(self):
        # 1e308 * 90 переполняет float до inf: это «выше ставки» (MON-08), а не NaN/inf от SSP.
        assert clamp_clearing_price("1e308", self.BID, fx_rate=90.0) == self.BID
        assert clamp_clearing_price("1e400", self.BID) == self.BID

    def test_invalid_price_is_checked_even_with_fx_rate(self):
        with pytest.raises(ValueError):
            clamp_clearing_price("-5", self.BID, fx_rate=90.0)
        with pytest.raises(ValueError):
            clamp_clearing_price("nan", self.BID, fx_rate=90.0)
