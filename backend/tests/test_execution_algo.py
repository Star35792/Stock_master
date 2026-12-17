from datetime import date
from decimal import Decimal

import pytest

from app.services.backtest_diagnostics import DEFAULT_PARTICIPATION, impact_rate
from app.services.execution_algo import (
    DEFAULT_PARTICIPATION_CAP,
    slice_order,
)

D = Decimal
TRADE_DATE = date(2026, 7, 17)


def _slice(
    *,
    quantity: int = 100,
    price: str = "10",
    market_amount: str = "100000",
    cap: str = "0.01",
    side: str = "buy",
):
    return slice_order(
        symbol="AAA",
        side=side,
        quantity=quantity,
        reference_price=D(price),
        market_amount=D(market_amount),
        trade_date=TRADE_DATE,
        participation_cap=D(cap),
    )


# --- 切片行为 ---


def test_single_slice_when_within_cap() -> None:
    # max_slice_notional = 100000 * 0.01 = 1000, total = 100 * 10 = 1000 → 1 片
    plan = _slice(quantity=100, price="10", market_amount="100000", cap="0.01")
    assert plan.slice_count == 1
    assert plan.slices[0].quantity == 100
    assert plan.slices[0].reference_price == D("10")
    assert sum(s.quantity for s in plan.slices) == 100


def test_slices_preserve_total_quantity() -> None:
    # max_slice_quantity = floor(5000*0.1/10) = 50, ceil(100/50) = 2
    plan = _slice(quantity=100, price="10", market_amount="5000", cap="0.1")
    assert plan.slice_count == 2
    assert [s.quantity for s in plan.slices] == [50, 50]
    assert sum(s.quantity for s in plan.slices) == 100


def test_last_slice_takes_remainder() -> None:
    # max_slice_quantity = floor(6000*0.1/10) = 60 → [60, 40]
    plan = _slice(quantity=100, price="10", market_amount="6000", cap="0.1")
    assert [s.quantity for s in plan.slices] == [60, 40]


def test_each_slice_notional_within_cap() -> None:
    plan = _slice(quantity=333, price="9.87", market_amount="12000", cap="0.05")
    assert plan.slice_count > 1
    for child in plan.slices:
        assert child.notional <= plan.max_slice_notional


def test_slice_indexes_are_sequential() -> None:
    plan = _slice(quantity=100, price="10", market_amount="5000", cap="0.1")
    assert [s.index for s in plan.slices] == [0, 1]


# --- 参与率与冲击成本联动（P4 口径）---


def test_peak_participation_within_cap() -> None:
    plan = _slice(quantity=333, price="9.87", market_amount="12000", cap="0.05")
    assert plan.peak_participation <= D("0.05")


def test_estimated_impact_matches_p4_formula() -> None:
    plan = _slice(quantity=100, price="10", market_amount="5000", cap="0.1")
    expected = sum(
        child.notional * impact_rate(child.notional / plan.market_amount)
        for child in plan.slices
    )
    assert plan.estimated_impact() == expected


def test_default_cap_shares_p4_participation() -> None:
    assert DEFAULT_PARTICIPATION_CAP == DEFAULT_PARTICIPATION == D("0.01")


# --- fail-closed 边界 ---


def test_single_share_over_cap_raises() -> None:
    with pytest.raises(ValueError, match="single share"):
        _slice(quantity=1, price="1000", market_amount="10000", cap="0.01")


def test_missing_market_amount_raises() -> None:
    with pytest.raises(ValueError, match="market_amount"):
        _slice(market_amount="0")


def test_invalid_cap_raises() -> None:
    for cap in ("0", "1.5", "-0.1"):
        with pytest.raises(ValueError, match="participation_cap"):
            _slice(cap=cap)


def test_invalid_side_raises() -> None:
    with pytest.raises(ValueError, match="side"):
        _slice(side="hold")


def test_invalid_quantity_raises() -> None:
    with pytest.raises(ValueError, match="quantity"):
        _slice(quantity=0)


def test_invalid_price_raises() -> None:
    with pytest.raises(ValueError, match="reference_price"):
        _slice(price="0")
