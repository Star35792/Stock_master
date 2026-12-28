from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    challenge_small_stock_netting as study,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

DAYS = [date(2025, 1, 6)+timedelta(days=i) for i in range(3)]
A, B, C = DAYS
NAMES = [f"{600001+i}.SH" for i in range(8)]
S, T, U = NAMES[:3]


def account(cls, *, price=10):
    quotes = {
        (s, d): Row(close=D(price), is_suspended=False) for d in DAYS for s in NAMES
    }
    inputs = Row(
        quotes=quotes, suspended_days=set(), marks={},
        industries={d: {s: s for s in NAMES} for d in DAYS},
    )
    status = Row(status=dict.fromkeys(quotes, "normal"))
    b = cls(small.Costs("base"), status)
    b.mark(A, inputs)
    return b, inputs


def test_budget_choice_uses_only_closing_exposure_and_one_real_order_batch():
    book, inputs = account(study.MatchedBook)
    original, market = account(locked.Book)
    for s in NAMES:
        inputs.quotes[s, B].close = D("15")
    weights = dict.fromkeys(NAMES, D("0.039"))
    original.allocate(A, market, weights, False)
    book.allocate(A, inputs, weights, False)
    assert original.projected_exposure(A, market) == D("0.16")
    assert book.projected_exposure(A, inputs) == D("0.32")
    assert book.orders == list(book.pending.values())
    assert len(book.orders) == 8 and len(book.budgets) == 1
    assert not book.trades and not book.positions and book.cash == small.CASH
    assert all(order.quantity == 200 for order in book.orders)
    assert all(order.limit == 11 for order in book.orders)
    assert sum(order.reserved for order in book.orders) <= D(47500)
    other, same = account(study.MatchedBook)
    other.allocate(A, same, weights, False)
    assert other.orders == book.orders and other.budgets == book.budgets


def test_nearest_keeps_zero_budget_and_supersedes_each_attempt_once():
    book, inputs = account(study.MatchedBook)
    book.retry_sells[S] = 0
    book.deferred_buys[T] = 200
    book.allocate(A, inputs, dict.fromkeys(NAMES, D()), False)
    assert book.budgets[0][1] == 0 and not book.orders
    assert book.counts["superseded"] == 2
    assert not book.deferred_buys and not book.retry_sells
    for weights, guard in (
        ({S: D("0.10")}, False), (dict.fromkeys(NAMES, D("0.10")), True),
        (dict.fromkeys(NAMES, D("0.20")), False),
    ):
        with pytest.raises(ValueError):
            book.allocate(A, inputs, weights, guard)


@pytest.mark.parametrize(("price", "skipped"), [(24, 1), (25, 0), (26, 0)])
def test_topup_filter_does_not_touch_first_buys_or_sells(price, skipped):
    book, inputs = account(study.TopUpBook, price=price)
    book.positions = defaultdict(int, {S: 100, T: 100})
    book.cash -= 200*price
    book.mark(B, inputs)
    book.freeze(B, inputs, {S: 200, T: 0, U: 100})
    assert book.counts["small_topup"] == skipped
    assert book.pending[T].quantity == -100 and book.pending[U].quantity == 100
    assert (S not in book.pending) == bool(skipped)
    assert book.cash == small.CASH - 200*price


def test_realized_daily_difference_is_distinct_from_difference_in_mean():
    def curve(percent):
        return Row(equity_curve=[
            Row(trade_date=d, total_equity=D(100), market_value=D(p))
            for d, p in zip(DAYS, percent, strict=True)
        ])

    left, right = curve([0, 50, 5]), curve([0, 5, 50])
    report = study.paired(left, right)
    assert report["exposure_delta"] == 0 and report["mean_abs_exposure_gap"] == D("0.30")
    assert report["maximum_abs_exposure_gap"] == D("0.45")
    assert study.paired(left, None) is None
    assert study.projection_gap({A: D(".15"), B: D(0)}, {A: D(0), B: D(".15")}) == D(".15")
    with pytest.raises(ValueError):
        study.projection_gap({A: D(0)}, {B: D(0)})


def test_comparison_refuses_a_changed_reference_book():
    accounts = {"base": {"latest": {"pnl": "1.01"}}}
    common = dict(phase_sha256="a", order_sha256="b", market_sha256="c",
                  initial_cash=D(50000), budget=D("0.50"))
    period = dict(control_sha256="a", baskets_sha256="b", sessions=20)
    phase = dict(offset=0, checks_sha256="x")
    old = dict(**common, periods={"recent": dict(
        **period, phases=[dict(phase, accounts=accounts)],
    )})
    new = dict(**common, periods={"recent": dict(
        **period, phases=[dict(phase, reference_sha256=study.replay.digest(accounts))],
    )})
    study.verify(new, old)
    accounts["base"]["latest"]["pnl"] = "1.02"
    with pytest.raises(ValueError, match="reference"):
        study.verify(new, old)


def test_freeze_equal_weight_decisions_without_changing_decimal_scale():
    assert study.compact_weights({}) == ([], None)
    symbols, weight = study.compact_weights({T: D("0.0150"), S: D("0.0150")})
    assert symbols == [S, T] and str(weight) == "0.0150"
    for invalid in ({S: D("0.1"), T: D("0.2")}, {S: D(0)}):
        with pytest.raises(ValueError, match="equal weights"):
            study.compact_weights(invalid)
    with pytest.raises(ValueError, match="unrecognized"):
        study.run(b"", b"", b"{}")
