"""Exact cash/risk comparisons and dividend-only orders on synthetic H books."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from app.strategies.income_impact import Gap, Quote
from app.strategies.income_payout import Position, review
from scripts.research import income_contributions, income_payout as rule
from scripts.research.income_impact import ImpactDay, Observation
from tests.test_income_holdings import DAYS, SYMBOLS, S, _book, audit
from tests.test_income_risk import _Close

T = SYMBOLS[1]


@pytest.mark.parametrize(
    "price,cash,units",
    [
        (1000, ".00000005", 1),
        (999, ".00999995", -1),
        (1000, ".000000049", 0),
        (999, ".009999951", 0),
        (990, ".1", 0),
    ],
)
def test_round_signed_cash_inclusive_stock_returns_before_aggregation(price, cash, units):
    quotes = [Quote(1000, None)] + [Quote(price, 1, D(cash))] + [Quote(price, 1)] * 59
    with localcontext(prec=3):
        position = Position.observe(101, (D(".10"), D(".02"), D(".01")), quotes)
    assert position.annual == F(13, 300)
    assert position.rates == (units,) + (0,) * 59


def _stock(rate, cash, price=1000):
    return Position(100, price, F(cash), (rate,) + (0,) * 59)


def test_absolute_loss_can_increase_when_income_improves_faster():
    holdings = {S: _stock(-4, 2), T: _stock(-1, 1)}
    main = review(holdings, [S, T], 100, control=False)
    control = review(holdings, [S, T], 100, control=True)
    assert main.loss == 500000**2 and main.annual == 300
    assert main.best == (T, 400, 600000**2)
    assert main.rejected == 1 and control.rejected == 0
    assert control.best == (S, 500, 900000**2)


def test_strict_gate_and_exact_yield_order_do_not_depend_on_decimal_precision():
    holdings = {T: _stock(-1, 1), S: _stock(-1, 1)}
    assert review(holdings, [T, S], 100, control=False).rejected == 2
    assert review(holdings, [T, S], 100, control=True).best.symbol == S
    tied = {**holdings, SYMBOLS[2]: _stock(-2, 1)}
    assert review(tied, [T, S], 100, control=False).best.symbol == S
    holdings[T] = _stock(-1, 1 + F(1, 10**40))
    with localcontext(prec=3):
        for control in (True, False):
            assert review(holdings, [S, T], 100, control=control).best.symbol == T
    holdings[T] = _stock(-1, 2, price=2500)
    assert review(holdings, [T, S], 100, control=True).best.symbol == S


@pytest.mark.parametrize("control", [True, False])
def test_zero_loss_on_either_side_disqualifies_the_comparison(control):
    stocks = {S: _stock(1, 1), T: _stock(-2, 1)}
    result = review(stocks, [S], 100, control=control)
    assert result.loss == 100000**2 and result.zero_candidates == 1 and result.best is None
    stocks[T] = _stock(-1, 1)
    assert review(stocks, [T], 100, control=control).best is None


def _run(
    arm=rule.NAME,
    *,
    payments=None,
    end=9,
    stress=False,
    supplemental=False,
    reject=False,
    late=False,
    fault="",
    gap=None,
    equal=False,
):
    book, batch = _book(name=arm, stress=stress, supplemental=supplemental)
    if arm in rule.ARMS:
        book.active = rule.policy(arm)
    if payments is None:
        payments = {4: {T: "2.40"}}
    batch.inputs.events = {
        DAYS[i]: {s: ExDateEvent(D(cash), D(), "cash_dividend") for s, cash in items.items()}
        for i, items in payments.items()
    }
    if reject:
        batch.inputs.quotes[S, DAYS[5]].open = D(11)
    # A common pre-window fall and no subsequent downs. Single-sided data remain usable.
    history = []
    for i in range(0 if fault == "short" else -60, end):
        day = DAYS[0] + timedelta(days=i)
        points = {}
        for s in SYMBOLS:
            price = 1100 if i < -42 and fault != "flat" else 1000
            cash = D(payments.get(i, {}).get(s, "0"))
            if fault == "cash" and s == T:
                cash = D()
            quote = Quote(price, 1, cash)
            if gap and i == gap[0] and s == SYMBOLS[-1]:
                quote = None if gap[1] == "missing" else replace(quote, amount_fen=None)
            points[s] = Observation(quote, None, Gap.ONE_SIDED)
        start = history[-60].day if len(history) >= 60 else None
        impact = ImpactDay(day, start, points, "synthetic")
        history.append(impact)
        if i < 0:
            continue
        market = batch.day(day)
        watch = {s: Row(annual_cash=(D(2) if s == S and not equal else D(1),) * 3) for s in SYMBOLS}
        if fault == "annual":
            watch[T].annual_cash = (D(1), D(1), D())
        if fault == "industry" and i >= 4:
            for s in SYMBOLS[:4]:
                market.industries[s] = market.industry(S)
        picks = SYMBOLS if i == 0 else ()
        if late:
            picks = SYMBOLS[:-1] if i == 0 else SYMBOLS[-1:] if i == 1 else ()
        if fault == "vacancy":
            picks = SYMBOLS[:-1]
        window = tuple(history[-61:])
        if fault == "repeated" and i == 4:
            window = (window[1], *window[1:])
        menu = Row(day=day, impact=impact, impact_window=window, close=_Close(market, picks, watch))
        book.step(market, {arm: menu})
        assert book.failure is None
    row = book.outcome(DAYS[:end])
    income_contributions.by_symbol(book, row)
    assert audit.base.report._values(audit.base.encoded(row), end - 1)["exit_fills"] == 0
    return book, row


@pytest.mark.parametrize("arm", rule.ARMS)
@pytest.mark.parametrize("stress", [True, False])
@pytest.mark.parametrize("supplemental", [True, False])
def test_one_receipt_close_one_lot_using_only_post_full_net_payments(arm, stress, supplemental):
    book, row = _run(
        arm, stress=stress, supplemental=supplemental, payments={4: {T: "1.20", SYMBOLS[3]: "1.20"}}
    )
    j, a = row["journal"], row["audit"]
    (event,) = j["refills"]
    assert event["symbol"] == S and event["quantity"] == 100
    assert event["signal"] == DAYS[4] and event["opened"] == DAYS[5]
    assert event["evidence"]["first"] == DAYS[4] - timedelta(days=60)
    assert event["evidence"]["loss_after_1e20"] > event["evidence"]["loss_1e20"]
    assert a["payout_opportunities"] == a["refill_orders"] == a["refill_fills"] == 1
    assert a["payout_funded"] == 8 and a["payout_risk_rejects"] == (7 if arm == rule.NAME else 0)
    assert j["payout_start"] == DAYS[1] and not j["payout_origin"]
    assert j["payout_received"] == row["stock_gross"] == D(1200)
    assert j["payout_balance"] == D(1200) - j["refill_debit"]
    assert j["refill_debit"] == D(1000) + j["refill_cost"] == event["debit"] < event["reserve"]
    assert not j["payout_reserved"] and book.holdings[S] == 600
    assert row["trades"] == 9 and not j["exits"]


def test_first_full_close_receipts_and_initial_cash_are_locked_even_if_affordable():
    events = {2: {T: "3"}, 4: {T: "2.20"}}
    _, row = _run(late=True, payments=events)
    _, h = _run("exit_daily", late=True, payments=events)
    j = row["journal"]
    assert row["path_sha256"] == h["path_sha256"]
    assert j["payout_start"] == DAYS[2] and j["payout_origin"] == D(1500)
    assert j["payout_received"] == j["payout_balance"] == D(1100)
    assert row["audit"]["payout_unfunded"] == 1
    # 1100 covers the limit only. A later receipt funds the fees as well.
    _, row = _run(late=True, payments={**events, 6: {T: ".04"}})
    assert row["journal"]["refills"][0]["signal"] == DAYS[6]


@pytest.mark.parametrize("arm", rule.ARMS)
def test_unfilled_seat_preserves_h_even_with_available_cash_and_eligible_holdings(arm):
    _, row = _run(arm, fault="vacancy")
    _, h = _run("exit_daily", fault="vacancy")
    assert row["path_sha256"] == h["path_sha256"] and row["trades"] == 7
    assert row["journal"]["payout_start"] is None
    assert row["journal"]["payout_origin"] == D(1200)
    assert not row["journal"]["payout_balance"] and not row["audit"]["payout_opportunities"]


def test_consecutive_receipts_use_actual_debit_and_current_shares_at_the_second_close():
    _, row = _run(rule.CONTROL, payments={4: {T: "2.4"}, 5: {T: "2.4"}})
    j = row["journal"]
    first, second = j["refills"]
    assert first["opened"] == second["signal"] == DAYS[5]
    assert first["symbol"] == S and second["symbol"] == T  # S now lacks room for a lot.
    assert second["evidence"]["annual"] == first["evidence"]["annual_after"]
    assert second["evidence"]["balance"] == D(2400) - first["debit"]
    assert j["payout_balance"] == D(2400) - first["debit"] - second["debit"]


def test_a_rejection_neither_spends_nor_retries_until_another_receipt():
    _, row = _run(reject=True, payments={4: {T: "2.4"}, 7: {T: ".1"}})
    j, a = row["journal"], row["audit"]
    first, second = j["refills"]
    assert first["reason"] == "limit_up" and second["signal"] == DAYS[7]
    assert second["evidence"]["balance"] == D(1250)
    assert j["payout_balance"] == D(1250) - second["debit"]
    assert a["refill_rejects"] == a["refill_fills"] == 1


def test_end_of_window_reservation_is_separate_from_spending():
    book, row = _run(end=5)
    j = row["journal"]
    assert j["payout_balance"] == D(1200) and not j["refill_debit"]
    assert j["payout_reserved"] == book.pending[0].reserve > D(1100)
    assert j["refills"][0]["status"] == "pending"
    assert row["audit"]["refill_pending"] == 1 and row["trades"] == 8
    book.active._spent = D("1")
    with pytest.raises(ValueError, match="payout audit"):
        book.active.finish(book)


@pytest.mark.parametrize("fault", ["annual", "short"])
def test_one_missing_held_input_blocks_even_an_unaffected_best_pick(fault):
    _, row = _run(fault=fault)
    assert row["audit"]["payout_missing"] == 1 and row["trades"] == 8


@pytest.mark.parametrize(
    "idx,kind,first", [(-56, "missing", 6), (-56, "amount", 4), (-55, "amount", 6)]
)
def test_a_gap_is_not_spliced_and_the_anchor_only_needs_a_price(idx, kind, first):
    _, row = _run(gap=(idx, kind), payments={4: {T: "2.4"}, 6: {T: ".1"}})
    assert row["journal"]["refills"][0]["signal"] == DAYS[first]


def test_skip_reasons_and_combined_yield_control_are_distinct():
    _, flat = _run(fault="flat")
    _, industry = _run(fault="industry")
    _, tied = _run(equal=True)
    _, control = _run(rule.CONTROL, equal=True)
    assert flat["audit"]["payout_zero_loss"] == 1
    assert industry["audit"]["payout_funded"] == 4
    assert tied["audit"]["payout_no_improvement"] == 1 and tied["trades"] == 8
    assert control["journal"]["refills"][0]["symbol"] == S


@pytest.mark.parametrize("fault", ["repeated", "cash"])
def test_calendar_and_settlement_mismatches_fail_closed(fault):
    with pytest.raises(ValueError, match="payout observation"):
        _run(fault=fault)
    with pytest.raises(ValueError, match="unknown"):
        rule.policy("exit_daily")
