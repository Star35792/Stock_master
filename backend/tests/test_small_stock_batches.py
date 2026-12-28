from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest import TargetWeightSignal
from scripts.research import (
    compare_small_stock_batches as batches,
    small_stock_close_orders as book,
)

DAYS = [date(2025, 3, 3) + timedelta(days=i) for i in range(3)]
A, B, C = DAYS
NAMES = [f"{600001+i}.SH" for i in range(12)]
S, T = NAMES[:2]


def inputs():
    bars = {(s, d): Row(is_suspended=False, close=D(10)) for d in DAYS for s in NAMES}
    return Row(
        quotes=bars, marks={}, suspended_days=set(),
        audit=Row(status=dict.fromkeys(bars, "normal")),
    )


def test_merge_before_rounding_and_leave_unavailable_slots_unallocated():
    market = inputs()
    names = {A: set(NAMES[:8]), B: set(NAMES[-8:])}
    latest, blend, audit = batches.weights(names, market)
    assert sum(latest[A].values()) == sum(blend[A].values()) == D("0.25")
    assert audit[1]["overlap"] == 4 and len(blend[B]) == 12
    assert blend[B][S] == D("0.03125") and blend[B][NAMES[4]] == D("0.0625")
    assert sum(latest[B].values()) == sum(blend[B].values()) == D("0.5")
    market.suspended_days.add((S, B))
    market.audit.status[T, B] = "unknown"
    recent, paired, cut = batches.weights(names, market)
    assert cut[1]["excluded"] == [S, T] and not {S, T} & paired[B].keys()
    assert sum(recent[B].values()) == sum(paired[B].values()) == D("0.4375")
    assert latest[A] == recent[A] and blend[A] == paired[A]


def test_projection_only_contains_orders_actually_locked_at_current_close():
    market = inputs()
    account = book.Book(None, None)
    account.daily = [Row(trade_date=A, market_value=D(14000), total_equity=D(50000))]
    account.pending = {
        S: book.Instruction(A, S, 0, 300, 300, D(11), D(3306)),
        T: book.Instruction(A, T, 500, 100, -400, D(9), D()),
    }
    account.deferred_buys[NAMES[3]] = 900
    assert account.projected_exposure(A, market) == D("0.26")
    market.quotes[S, B].close = D(9)
    assert account.projected_exposure(A, market) == D("0.26")
    with pytest.raises(ValueError, match="date"):
        account.projected_exposure(B, market)
    account.daily[-1].market_value = D(0)
    with pytest.raises(ValueError, match="invalid"):
        account.projected_exposure(A, market)


def test_projection_grid_and_zero_exposure():
    names = {A: set(NAMES[:8]), B: set(NAMES[-8:])}
    observed = {A: D("0.16"), B: D(0)}
    plans = batches.projected(names, observed)
    assert list(plans[A]) == NAMES[:8] and set(plans[A].values()) == {D("0.02")}
    assert sum(plans[B].values()) == 0
    for bad in ({A: D(0)}, {**observed, A: D("-0.1")}, {**observed, A: D("1.1")}):
        with pytest.raises(ValueError, match="projection"):
            batches.projected(names, bad)


def test_basket_rejects_duplicates_missing_and_wrong_dates():
    signals = [TargetWeightSignal(A, s, D("0.125")) for s in NAMES[:8]]
    assert batches.baskets(signals, [A]) == {A: set(NAMES[:8])}
    for seq in (signals+[signals[0]], signals[:-1], signals+[TargetWeightSignal(C, S, D())]):
        with pytest.raises(ValueError):
            batches.baskets(seq, [A])
    with pytest.raises(ValueError, match="double count"):
        batches.evaluate(None, [], {}, 10)


def test_effective_names_are_conditional_on_nonempty_holdings_only():
    positions = [Row(trade_date=d, market_value=D(v)) for d, v in [(A, 50), (A, 50), (C, 75)]]
    assert batches.effective_names(Row(positions=positions)) == D("1.5")
    assert batches.effective_names(Row(positions=[])) is None
