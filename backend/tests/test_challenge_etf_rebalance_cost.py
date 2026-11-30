from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.backtest import TargetWeightSignal
from app.backtest.engine import EquitySnapshot, FrozenOpeningOrder, PendingOpeningOrder
from scripts.research.challenge_etf_rebalance_cost import (
    MINIMUM_NOTIONAL,
    BuyCostFilteredOpeningEngine,
    CostFilteredOpeningEngine,
    stress_with_pending_buy,
)

REVIEW = date(2020, 1, 2)
OPENING = date(2020, 1, 3)
SYMBOL = "510300.SH"


def freeze(engine, *, held, equity=100000, cash=90000, target="0.10", close="4"):
    return engine(initial_cash=Decimal(100000))._freeze_opening_order(
        TargetWeightSignal(REVIEW, SYMBOL, Decimal(target)), OPENING,
        SimpleNamespace(
            close=Decimal(close), adjust_type="none", security_type="etf",
            is_suspended=False,
        ),
        Decimal(equity), held, Decimal(cash), price_tick=Decimal("0.001"),
    )


def test_fee_threshold_uses_cash_capped_quantity_and_clears_funding_when_skipped():
    assert MINIMUM_NOTIONAL == Decimal("3333.34")
    cases = (CostFilteredOpeningEngine, BuyCostFilteredOpeningEngine)
    for engine in cases:
        assert freeze(engine, held=1600).quantity_delta == 900
        skipped = freeze(engine, held=1600, cash=2600)
        assert skipped.quantity_delta == skipped.reserved_cash == 0
        assert skipped.buy_price_ceiling is None
        assert freeze(engine, held=0, equity=20000).quantity_delta == 500


def test_buy_only_threshold_keeps_small_sale_and_both_thresholds_keep_full_exit():
    assert freeze(CostFilteredOpeningEngine, held=2700).quantity_delta == 0
    assert freeze(BuyCostFilteredOpeningEngine, held=2700).quantity_delta == -200
    assert freeze(CostFilteredOpeningEngine, held=100, target="0").quantity_delta == -100
    assert freeze(CostFilteredOpeningEngine, held=100, equity=400).quantity_delta == -100


def test_pending_stress_adjusts_cash_and_shares_but_excludes_receivable_from_cash():
    snapshot = EquitySnapshot(REVIEW, Decimal(90000), Decimal(9900), Decimal(100000), Decimal(100))
    buy = FrozenOpeningOrder(REVIEW, OPENING, SYMBOL, 500, Decimal("4.4"), Decimal(2205))
    closes = {REVIEW: Decimal(4)}
    result = SimpleNamespace(
        equity_curve=[snapshot],
        closing_opening_orders={REVIEW: (PendingOpeningOrder(buy, OPENING),)},
    )
    drop, day, branch = stress_with_pending_buy(result, closes, 10)
    growth = Decimal("1.10") ** 10
    assert drop == 1 - Decimal(87795) / (Decimal(87895) + Decimal(11900) * growth)
    assert (day, branch) == (REVIEW, "pending_buy_filled")
    result.closing_opening_orders.clear()
    assert stress_with_pending_buy(result, closes, 10) == (
        1 - Decimal(90000) / (Decimal(90100) + Decimal(9900) * growth),
        REVIEW,
        "unchanged_position",
    )
