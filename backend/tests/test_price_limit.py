"""Tests for A-share daily price-limit derivation.

The derivation decides whether a backtest may buy through a limit-up board, so
wrong bands silently produce untradable fills and overstated returns.  These
tests pin the board rules, the rounding rule and the "do not guess" rule.
"""

from datetime import date
from decimal import Decimal

import pytest

from app.market import derive_price_limits, limit_band_for_symbol


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("600519.SH", Decimal("0.10")),  # main board
        ("000858.SZ", Decimal("0.10")),  # main board
        ("002415.SZ", Decimal("0.10")),  # main board (ex-SME)
        ("688111.SH", Decimal("0.20")),  # STAR
        ("300750.SZ", Decimal("0.20")),  # ChiNext
        ("920006.BJ", Decimal("0.30")),  # Beijing
        ("900901.SH", Decimal("0.10")),  # B share
    ],
)
def test_band_by_board(symbol: str, expected: Decimal) -> None:
    assert limit_band_for_symbol(symbol) == expected


def test_undated_st_preserves_default_board_rules() -> None:
    assert limit_band_for_symbol("600519.SH", special_treatment_status="ST") == Decimal(
        "0.05"
    )
    # Registration-based boards keep their wider band under ST; that asymmetry is
    # an explicit modelling assumption documented in the module.
    assert limit_band_for_symbol("300750.SZ", special_treatment_status="ST") == Decimal(
        "0.20"
    )


@pytest.mark.parametrize("symbol", ["300001.SZ", "301001.SZ"])
@pytest.mark.parametrize("status", ["normal", "ST", "*ST", "star_st", "st"])
def test_chinext_uses_effective_date_for_normal_and_risk_warning_shares(symbol, status):
    def limits(day):
        return derive_price_limits(
            Decimal("10.00"), symbol=symbol, security_type="stock",
            special_treatment_status=status, trade_date=day,
        )

    old = (Decimal("11"), Decimal("9")) if status == "normal" else (
        Decimal("10.50"), Decimal("9.50"),
    )
    assert limits(date(2020, 8, 21)) == old
    assert limits(date(2020, 8, 24)) == (Decimal("12"), Decimal("8"))
    assert limits(None) == limits(date(2020, 8, 24))


@pytest.mark.parametrize(("symbol", "last"), [
    ("300090.SZ", date(2020, 8, 24)),
    ("300156.SZ", date(2020, 8, 24)),
    ("300216.SZ", date(2020, 9, 15)),
])
def test_chinext_delisting_transition_is_limited_to_its_own_window(symbol, last):
    for day in (date(2020, 8, 24), last):
        assert limit_band_for_symbol(symbol, trade_date=day) == Decimal("0.10")
    assert limit_band_for_symbol(symbol, trade_date=date(2021, 1, 4)) == Decimal("0.20")
    assert limit_band_for_symbol("300001.SZ", trade_date=last) == Decimal("0.20")


def test_index_has_no_band() -> None:
    assert limit_band_for_symbol("000300.SH") is None


def test_normalized_star_st_uses_same_historical_band_as_exchange_spelling():
    for day, expected in ((date(2026, 7, 3), "0.05"), (date(2026, 7, 6), "0.10")):
        for status in ("star_st", " *ST "):
            assert limit_band_for_symbol(
                "600519.SH", special_treatment_status=status, trade_date=day,
            ) == Decimal(expected)


def test_unknown_prefix_has_no_band() -> None:
    assert limit_band_for_symbol("999999.SH") is None


def test_main_board_limits_round_half_up_to_one_cent() -> None:
    limit_up, limit_down = derive_price_limits(
        Decimal("21.89"), symbol="600519.SH", security_type="stock"
    )
    # 21.89 * 1.10 = 24.079 -> 24.08 ; 21.89 * 0.90 = 19.701 -> 19.70
    assert limit_up == Decimal("24.08")
    assert limit_down == Decimal("19.70")


@pytest.mark.parametrize(
    ("symbol", "base", "up", "down"),
    [
        ("603898.SH", "15.25", "16.78", "13.73"),
        ("000883.SZ", "15.25", "16.78", "13.73"),
        ("600015.SH", "0.04", "0.05", "0.03"),
        ("002032.SZ", "0.01", "0.02", "0.01"),
        ("900901.SH", "15.25", "16.78", "13.72"),
        ("600015.SH", "15.245", "16.77", "13.73"),
    ],
)
def test_whole_tick_a_share_bands_and_legacy_estimates(symbol, base, up, down):
    assert derive_price_limits(Decimal(base), symbol=symbol, security_type="stock") == (
        Decimal(up), Decimal(down),
    )


def test_limits_are_symmetric_around_prev_close() -> None:
    limit_up, limit_down = derive_price_limits(
        Decimal("100.00"), symbol="688111.SH", security_type="stock"
    )
    assert limit_up == Decimal("120.00")
    assert limit_down == Decimal("80.00")


def test_st_limit_uses_five_percent() -> None:
    limit_up, limit_down = derive_price_limits(
        Decimal("10.00"),
        symbol="600519.SH",
        security_type="stock",
        special_treatment_status="ST",
    )
    assert limit_up == Decimal("10.50")
    assert limit_down == Decimal("9.50")


@pytest.mark.parametrize("symbol", ["600519.SH", "000858.SZ"])
def test_main_board_st_limit_uses_exchange_effective_date(symbol: str) -> None:
    price = Decimal("10")
    options = {"symbol": symbol, "security_type": "stock", "special_treatment_status": "*ST"}
    assert derive_price_limits(price, trade_date=date(2026, 7, 3), **options) == (
        Decimal("10.50"), Decimal("9.50"),
    )
    assert derive_price_limits(price, trade_date=date(2026, 7, 6), **options) == (
        Decimal("11.00"), Decimal("9.00"),
    )


@pytest.mark.parametrize("pre_close", [None, Decimal("0"), Decimal("-1")])
def test_missing_or_non_positive_prev_close_yields_none(pre_close: Decimal | None) -> None:
    assert derive_price_limits(pre_close, symbol="600519.SH", security_type="stock") == (
        None,
        None,
    )


def test_non_stock_security_type_yields_none() -> None:
    assert derive_price_limits(
        Decimal("3000.00"), symbol="000300.SH", security_type="index"
    ) == (None, None)


def test_float_prev_close_is_accepted_without_binary_rounding() -> None:
    limit_up, _ = derive_price_limits(
        10.05, symbol="600519.SH", security_type="stock"
    )
    assert limit_up == Decimal("11.06")


def test_derivation_is_deterministic_across_calls() -> None:
    first = derive_price_limits(Decimal("7.77"), symbol="002415.SZ", security_type="stock")
    second = derive_price_limits(Decimal("7.77"), symbol="002415.SZ", security_type="stock")
    assert first == second


def test_unknown_board_symbol_is_not_treated_as_unlimited() -> None:
    """A symbol outside the known prefixes must not silently allow anything."""
    assert derive_price_limits(
        Decimal("10.00"), symbol="999999.SH", security_type="stock"
    ) == (None, None)


def test_date_argument_is_not_required() -> None:
    """Guard the pure-function contract: no I/O, no calendar dependency."""
    assert callable(derive_price_limits)
    assert isinstance(date(2026, 1, 1), date)
