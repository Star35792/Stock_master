import json
from dataclasses import asdict
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    main_board_tax_account as ledger,
    replay_main_board_tax as review,
    stock_suspension_ledger as suspended,
)
from tests.test_main_board_account import DAYS, WEIGHT, A, B, C, E, F, S, simulated
from tests.test_match_main_board_starts import deferred


def example(*, mode="base", exit=True, post=True, halt=False, split=3):
    def create(mode, pool):
        return ledger.create(mode, pool, post=post)

    weights = {A: {S: WEIGHT}}
    if exit:
        weights[E] = {}
    events = {d: {S: ExDateEvent(D("1"), D(), "cash_dividend")} if d == C else {} for d in DAYS}
    return simulated(
        weights, mode=mode, events=events, factory=create, split=split,
        suspended={F} if halt else set(),
    )


@pytest.mark.parametrize("mode", ["base", "stress"])
def test_real_sale_debits_once_after_fill_and_before_close_across_segments(mode):
    state, row = example(mode=mode)
    shadow, control = example(mode=mode, post=False)
    new = state.book
    assert "total" in row
    assert new.sale_tax == {F: D(100)}
    assert new.daily[2].cash == new.daily[1].cash + D(500)
    assert new.daily[-1].cash == new.trades[-1].cash_after - D(100)
    assert new.tax.positions == {}
    assert new.reconciliation()["by_rate"]["20"]["tax"] == D(100)
    line, = review.example_lines(new)
    assert (line["symbol"], line["acquired"], line["day"], line["shares"]) == (S, B, F, 500)
    prior = shadow.book.reconciliation()
    assert prior["withheld_on_payment"] == (D(100) if mode == "stress" else D())
    bridge = review.difference(control, row, prior, new.reconciliation())
    assert bridge["residual"] == 0 and not bridge["grants"]
    assert bridge["difference"] == (D() if mode == "stress" else -D(100))
    other, compact = example(mode=mode, split=None)
    assert row == compact and new.reconciliation() == other.book.reconciliation()


@pytest.mark.parametrize("attempt", [False, True])
def test_open_position_or_failed_sell_does_not_prepay(attempt):
    state, row = example(exit=attempt, halt=attempt)
    assert "total" in row
    b = state.book
    assert b.tax.positions == {S: 500} and not b.sale_tax
    rec = b.reconciliation()
    assert rec["gross"] == D(500) and not rec["tax"] and rec["pending_tax"] == D(100)


@pytest.mark.parametrize("mode", ["defer_floor", "defer_stress"])
def test_suspended_record_entitlement_precedes_late_receipt_and_tax(mode):
    def create(mode, pool):
        st = ledger.create(mode, pool)
        st.book.facts = deferred(mode, pool).book.facts
        return st

    events = {d: {S: ExDateEvent(D(), D(), "unsupported")} if d == C else {} for d in DAYS}
    state, row = simulated(
        {A: {S: WEIGHT}, E: {}}, events=events, mode=mode, suspended={C}, factory=create,
    )
    assert "total" in row
    b = state.book
    assert b.daily[1].cash == b.daily[2].cash
    assert b.daily[3].cash == b.daily[2].cash + D("56.50")
    assert b.notes[1][:2] == (C, D("56.50"))
    assert b.sale_tax == {F: D("11.30")} and not b.reconciliation()["withheld_on_payment"]
    assert b.daily[-1].cash == b.trades[-1].cash_after - D("11.30")


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("scenario", ["base", "stress"])
def test_quote_amount_and_archived_decimal_scales_match(side, scenario):
    args = dict(
        reference_price=D("10.0000"), quantity=500, side=side, symbol=S,
        security_type="stock", trade_date=B,
    )
    before = ledger.costs.OpeningCosts(scenario).apply(**args)
    after = ledger.Charges(scenario).apply(**args)
    assert json.dumps(asdict(before), default=str) == json.dumps(asdict(after), default=str)
    with pytest.raises(ValueError, match="ETF"):
        ledger.Charges(scenario).apply(**{**args, "security_type": "etf"})


def test_incomplete_or_contradictory_dates_must_not_fall_back_silently():
    amount = D("0.5")
    values = (S, C, amount, None, None, "test", 2)
    inputs = Row(calendar={S: DAYS}, suspended_days=set(), events={
        C: {S: ExDateEvent(amount, D(), "cash_dividend")},
    })

    def check(rows):
        con = Row(execute=lambda *args: Row(fetchall=lambda: rows))
        return ledger.verify_missing_dates(con, DAYS, inputs)

    assert check([values])["observations"] == 1
    for rows in (
        [], [values, values], [(*values[:3], B, *values[4:])],
        [(*values[:4], C, *values[5:])], [(S, C, D("0.6"), *values[3:])],
    ):
        with pytest.raises(ValueError):
            check(rows)


@pytest.mark.parametrize(("tax", "rate"), [
    ({F: D(10)}, D(".2")), ({B: D(10)}, D()), ({F: D("0.001")}, D()),
    ({F: 10}, D()), ({F: D(-1)}, D()), ({F: D("NaN")}, D()),
])
def test_invalid_tax_blocked_before_deferred_settlement(tax, rate):
    context = Row(tax_rate=rate, days=DAYS)
    out = Row(trades=[Row(trade_date=F, side="sell")])
    with pytest.raises(ValueError, match="duplicate dividend"):
        suspended.Ledger.verify(context, out, dividend_tax=tax)


def test_double_charging_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        review.difference(
            {"final": "50000"}, {"final": "49990"}, {"tax": "10", "withheld_on_payment": "0"},
            {"withheld_on_payment": "10"},
        )
