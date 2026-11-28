from decimal import Decimal

import pytest

from scripts.research.challenge_conditional_portfolio_drawdown import (
    MAX_DRAWDOWN,
    Position,
    blocked_exit_witness,
    pending_buy_envelope,
    price_step,
    rotate_after_refusal,
    serial_exit_envelope,
)
from scripts.research.challenge_stock_second_buy import challenge
from scripts.research.compare_stock_condition_eligibility import ELIGIBLE


def test_serial_sell_deadline_includes_preceding_symbols_and_wait() -> None:
    large = Position("601298.SH", 1000, Decimal("10"))
    small = Position("601998.SH", 100, Decimal("10"))
    parameters = dict(cash=Decimal(89000), peak=Decimal(100000), wait=1, refusals=2,
                      exit_cash_debit_cap=Decimal("10.02"))
    large_first = serial_exit_envelope((large, small), **parameters)
    reversed_order = serial_exit_envelope((small, large), **parameters)
    assert [slot.last_open for slot in large_first.slots] == [4, 7]
    assert large_first.slots[0].maximum_price == Decimal("14.64")
    assert large_first.equity_floor == Decimal("88989.98")
    assert large_first.drawdown_ceiling < reversed_order.drawdown_ceiling


def test_pending_buy_reserves_cash_without_using_sale_proceeds() -> None:
    held = Position("601298.SH", 400, Decimal("10"))
    pending = Position("601998.SH", 500, Decimal("10"))
    result = pending_buy_envelope(
        (held,), pending, cash=Decimal(96000), peak=Decimal(100000),
        reserved_cash=Decimal("5005.29"), wait=3, refusals=5,
        exit_cash_debit_cap=Decimal("10.02"),
    )
    assert result.equity_floor == Decimal("90984.69")
    assert [slot.last_open for slot in result.slots] == [9, 15]


def test_second_stock_challenge_applies_separate_refusal_counts_and_reserves_cash() -> None:
    rows = [
        {"symbol": "601333.SH", "close": Decimal("3.20"), "scenario_limit": Decimal("2.82"),
         "reason": ELIGIBLE},
        {"symbol": "601916.SH", "close": Decimal("3.10"), "scenario_limit": Decimal("3.06"),
         "reason": ELIGIBLE},
        {"symbol": "600001.SH", "reason": "missing"},
    ]
    first, reverse = challenge(rows)
    assert (first["first"], first["second"]) == ("601333.SH", "601916.SH")
    assert (reverse["first"], reverse["second"]) == ("601916.SH", "601333.SH")
    assert first["both_filled_cash"] == reverse["both_filled_cash"] == Decimal("99401.965485")
    floor = Decimal("99391.945485")
    assert first["per_stock"].equity_floor == first["shared"].equity_floor == floor
    assert [slot.last_open for slot in first["per_stock"].slots] == [38, 69]
    assert [slot.last_open for slot in first["shared"].slots] == [38, 39]
    assert first["shared"].drawdown_ceiling < MAX_DRAWDOWN < first["per_stock"].drawdown_ceiling
    assert first["approved_shares"] == reverse["approved_shares"] == 0


def test_same_four_stock_exposure_can_breach_with_any_first_symbol() -> None:
    positions = (
        Position("601298.SH", 500, Decimal("10.06")),
        Position("601998.SH", 500, Decimal("9.10")),
        Position("600803.SH", 200, Decimal("19.20")),
        Position("605008.SH", 300, Decimal("13.71")),
    )
    for first in positions:
        order = (first, *(p for p in positions if p != first))
        parameters = dict(cash=Decimal("82617.980908"), peak=Decimal("100150.980908"))
        assert blocked_exit_witness(order, horizon=27, **parameters) is None
        witness = blocked_exit_witness(order, horizon=30, **parameters)
        assert witness is not None
        assert witness.first_symbol == first.symbol
        assert witness.refused_openings in (28, 29)
        assert witness.drawdown > MAX_DRAWDOWN
        rotated = rotate_after_refusal(order, witness=witness, **parameters)
        assert tuple(sale.opening for sale in rotated.sells) == (2, 3, 4)
        assert rotated.still_held == (first.symbol,)
        assert rotated.drawdown < Decimal("0.10")


def test_minimum_tick_band_and_input_guards() -> None:
    assert price_step("601298.SH", Decimal("0.04"), rising=True) == Decimal("0.05")
    assert price_step("601298.SH", Decimal("0.04"), rising=False) == Decimal("0.03")
    assert price_step("601298.SH", Decimal("0.01"), rising=False) == Decimal("0.01")
    with pytest.raises(ValueError, match="whole cents"):
        Position("601298.SH", 100, Decimal("10.001"))
    with pytest.raises(ValueError, match="main-board"):
        Position("300001.SZ", 100, Decimal("10.01"))
