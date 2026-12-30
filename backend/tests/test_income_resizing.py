"""Partial additions and sales through H's original auction and FIFO ledger."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace as Row

import pytest

from app.backtest.cash_dividend_tax import CashRight, TaxLot
from app.backtest.stock_scenario import ExDateEvent
from app.strategies import income_variance as variance
from app.strategies.income_impact import Gap, Quote
from scripts.research import income_resizing as rule, income_turnover
from scripts.research.income_impact import ImpactDay, Observation
from tests.test_income_holdings import DAYS, SYMBOLS, S, _book, audit
from tests.test_income_risk import _Close

LOW, MID, HIGH = 400000, 800000, 2000000


def _run(
    arm=rule.NAME,
    *,
    rates=None,
    end=7,
    stress=False,
    supplemental=False,
    reject=None,
    cash_day=None,
    gap=None,
    last=None,
    price=10,
    single=False,
    fault=None,
):
    book, batch = _book(name=arm, stress=stress, supplemental=supplemental)
    if arm in rule.ARMS:
        book.active = rule.policy(arm)
    book.stocks = income_turnover.Ledger(supplemental=supplemental)
    batch.inputs.events.clear()
    if cash_day is not None:
        batch.inputs.events[DAYS[cash_day]] = {S: ExDateEvent(D(".10"), D(), "cash_dividend")}
    for i, day in enumerate(DAYS[:end]):
        mark = D(price if i else 10)
        rate = (rates or {}).get(i, MID)
        series, rows = {}, {}
        for s in SYMBOLS:
            bar = batch.inputs.quotes[s, day]
            bar.close = mark
            bar.low, bar.high = min(mark, D(9)), max(mark, D(11))
            if i > 1:
                bar.open = mark
                batch.policy.bands[s, day] = ("test", mark * D("1.1"), mark * D(".9"))
            if s == S and i == 2 and reject:
                bar.open = D(reject)
            terms = D(".10") if cash_day == i and s == S and fault != "cash" else D()
            point = Quote(int(mark * 100), 1000, terms)
            rows[s] = Observation(point, None, Gap.ONE_SIDED)
            if i != gap or s != SYMBOLS[-1]:
                series[s] = variance.Series(
                    point.close_fen + int(fault == "price"), (rate, -rate) * 30
                )
        market = batch.day(day)
        if i and single:
            for s in SYMBOLS[1:]:
                market._limits[s] = None, None
        picks = SYMBOLS if i == 0 else ()
        if last is not None:
            picks = SYMBOLS[:-1] if i == 0 else SYMBOLS[-1:] if i == last else ()
        impact = ImpactDay(day, day - timedelta(days=60), rows, "synthetic")
        series["600099.SH"] = variance.Series(1000, (0,) * 60)
        menu = Row(day=day, close=_Close(market, picks, {}), series=series, impact=impact)
        book.step(market, {arm: menu})
        assert book.failure is None
    row = book.outcome(DAYS[:end])
    assert audit.base.report._values(audit.base.encoded(row), end - 1)["exit_fills"] == 0
    assert not row["journal"]["exits"] and not book.active.live
    return book, row


@pytest.mark.parametrize("arm", [rule.ADD, rule.CUT, rule.NAME])
@pytest.mark.parametrize("rate,side,quantity", [(LOW, "add", 100), (HIGH, "cut", -100)])
def test_full_book_adjusts_one_lot_after_the_real_opening_purchase(arm, rate, side, quantity):
    book, row = _run(arm, rates={1: rate})
    j, a = row["journal"], row["audit"]
    assert len(j["entries"]) == len(book.holdings) == 8 and a[f"resize_{side}_days"] == 1
    if (arm, side) in ((rule.CUT, "add"), (rule.ADD, "cut")):
        assert not j["resizes"] and row["trades"] == 8
        return
    (event,) = j["resizes"]
    assert event["signal"] == DAYS[1] and event["opened"] == DAYS[2]
    assert event["symbol"] == S and event["side"] == side and event["quantity"] == quantity
    assert event["held"] == 500 and book.holdings[S] == 500 + quantity
    assert event["status"] == "filled" and event["price"] == D(10)
    assert abs(event["after"] - Fraction(1, 100)) < abs(event["before"] - Fraction(1, 100))
    assert event["cost"] == book.fills[-1][6] and not event["tax"]
    assert (
        a[f"resize_{side}_signals"] == a[f"resize_{side}_orders"] == a[f"resize_{side}_fills"] == 1
    )
    assert row["trades"] == 9 and row["final"] == D(50000) - row["friction"]


@pytest.mark.parametrize("price,side", [(5, "add"), (30, "cut")])
def test_cash_control_uses_the_same_complete_panel_but_its_own_target(price, side):
    _, row = _run(rule.CONTROL, price=price, gap=1, end=4)
    event = row["journal"]["resizes"][0]
    assert row["audit"]["resize_missing"] == 1
    assert event["side"] == side and event["signal"] == DAYS[2]
    goal = Fraction(4, 5)
    assert abs(event["after"] - goal) < abs(event["before"] - goal)


@pytest.mark.parametrize("arm", rule.ARMS)
def test_no_adjustment_until_all_seats_are_filled_and_every_series_is_present(arm):
    choices = dict(last=3, gap=4, end=5, rates={1: HIGH, 2: LOW, 3: HIGH, 4: LOW})
    _, row = _run(arm, **choices)
    _, h = _run("exit_daily", **choices)
    assert row["path_sha256"] == h["path_sha256"] and not row["journal"]["resizes"]
    assert row["audit"]["resize_missing"] == 1


@pytest.mark.parametrize("stress", [True, False])
@pytest.mark.parametrize("supplemental", [True, False])
def test_partial_sale_then_addition_uses_only_settled_sales_and_actual_fifo_tax(
    stress, supplemental
):
    book, row = _run(rates={2: HIGH, 3: LOW}, cash_day=2, stress=stress, supplemental=supplemental)
    sale, addition = row["journal"]["resizes"]
    assert sale["opened"] == addition["signal"] == DAYS[3]
    assert sale["held"] == 500 and addition["held"] == 400 and book.holdings[S] == 500
    assert sale["tax_cap"] == sale["tax"] == row["tax"] == D("2")
    assert addition["tax_cap"] == addition["tax"] == 0 and addition["reserve"] > D(1100)
    assert row["pending_tax"] == D(8) and row["stock_gross"] == D(50)
    assert row["final"] == D(50048) - row["friction"]
    assert book.stocks.flows[S].tax == sale["tax"] and book.stocks.flows[S].partial


def test_reductions_stop_before_removing_the_last_lot():
    book, row = _run(rule.CUT, rates={i: HIGH for i in range(1, 7)}, single=True)
    assert [event["held"] for event in row["journal"]["resizes"]] == [500, 400, 300, 200]
    assert book.holdings[S] == 100 and len(book.holdings) == 8
    assert row["audit"]["resize_cut_days"] == 6 and row["audit"]["resize_cut_fills"] == 4


@pytest.mark.parametrize("rate,deny,reason", [(LOW, 11, "limit_up"), (HIGH, 9, "limit_down")])
def test_rejection_expires_and_the_same_close_can_reverse_direction(rate, deny, reason):
    opposite = HIGH if rate == LOW else LOW
    _, row = _run(rates={1: rate, 2: opposite}, reject=deny)
    first, second = row["journal"]["resizes"]
    assert first["status"] == "rejected" and first["reason"] == reason and "price" not in first
    assert row["audit"][f"resize_{first['side']}_rejects"] == 1
    assert second["signal"] == first["opened"] == DAYS[2] and second["status"] == "filled"
    assert second["quantity"] == -first["quantity"] and second["held"] == first["held"] == 500


def test_a_blocked_sale_is_not_a_persistent_exit_or_a_tax_debit():
    book, row = _run(rates={1: HIGH}, cash_day=2)
    (event,) = row["journal"]["resizes"]
    assert event["reason"] == "action_or_halt" and event["status"] == "rejected"
    assert book.holdings[S] == 500 and not row["tax"] and row["stock_gross"] == D(50)
    assert row["audit"]["resize_cut_rejects"] == 1 and not row["audit"]["exit_unresolved"]


@pytest.mark.parametrize("rate,side", [(LOW, "add"), (HIGH, "cut")])
def test_terminal_pending_order_is_not_a_fill_or_an_exit(rate, side):
    book, row = _run(rates={1: rate}, end=2)
    (event,) = row["journal"]["resizes"]
    assert event["status"] == "pending" and "opened" not in event
    assert row["audit"][f"resize_{side}_pending"] == row["pending"] == 1
    assert not row["audit"]["exit_pending"] and row["trades"] == 8
    book.pending = (replace(book.pending[0], reserve=D("0.12")),)
    with pytest.raises(ValueError, match="journal"):
        book.active.finish(book)


def test_fifo_first_lot_rounds_once_and_the_sale_must_cover_tax_after_fees():
    right = CashRight(DAYS[1], DAYS[0], False, D(".0004"))
    lots = (
        TaxLot(DAYS[0], 50, (right,)),
        TaxLot(DAYS[0], 50, (right,)),
        TaxLot(DAYS[0], 100, (replace(right, cash_per_share=D(50)),)),
    )
    assert rule._tax_cap(lots, 200, DAYS[2]) == D(".01")
    with pytest.raises(ValueError, match="inventory"):
        rule._tax_cap(lots, 199, DAYS[2])
    book = Row(
        holdings={S: 200},
        cash=D(),
        setup=Row(stress=False),
        tariffs=rule.orders.HUAXIN,
        stocks=Row(tax=Row(lots={S: lots})),
    )
    market = Row(day=DAYS[1], reservation=lambda s: (D(11), D(".01")))
    assert not rule._cuts(book, market)
    book.cash = D(".01")
    assert rule._cuts(book, market)[S]["tax_cap"] == D(".01")
    book.holdings[S] = 199
    assert not rule._cuts(book, market)


def test_tax_bound_can_fall_over_a_closed_market_and_cross_an_age_bracket():
    right = CashRight(DAYS[2], DAYS[1], False, D(".40"))
    lots = (TaxLot(DAYS[0], 200, (right,)),)
    anniversary = DAYS[0].replace(month=5)
    assert rule._tax_cap(lots, 200, anniversary) == D(8)
    assert rule._tax_cap(lots, 200, anniversary + timedelta(days=1)) == D(4)


@pytest.mark.parametrize("key", ["price", "cost", "tax"])
def test_modified_adjustment_cannot_reconcile_with_the_original_auction_or_tax(key):
    book, row = _run(rates={2: HIGH}, cash_day=2)
    row["journal"]["resizes"][0][key] += D(".01")
    with pytest.raises(ValueError, match="journal"):
        book.active.finish(book)


@pytest.mark.parametrize("fault", ["price", "cash"])
def test_settlement_conflicts_fail_closed(fault):
    with pytest.raises(ValueError, match="settlement"):
        _run(cash_day=2, fault=fault)
    with pytest.raises(ValueError, match="unknown"):
        rule.policy("exit_daily")
