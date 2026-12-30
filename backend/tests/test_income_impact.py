"""Exact synthetic comparisons and real H account execution. No historical outcomes."""

from dataclasses import replace
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from math import prod
from statistics import median
from types import SimpleNamespace as Row

import pytest

from app.strategies.income_impact import Gap, Quote, reviews
from scripts.research import income_impact as rule, income_turnover as turnover
from tests.test_income_risk import S, _Close, _launch, audit


def _series(steps=(-2, 1), down_amount=1000000, count=60, initial=1000):
    series = [Quote(initial, None)]
    for i in range(count):
        step = steps[i % len(steps)]
        series.append(Quote(series[-1].close_fen + step, down_amount if step < 0 else 1000000))
    return series


@pytest.mark.parametrize(
    "steps,turnover,impact,move",
    [
        ((-2, 1), 1000000, True, True),
        ((-2, 1), 10000000, False, True),
        ((-1, -1, 2, -1, -1), 100000, True, False),
        ((-1, -1, 2, -1, -1), 1000000, False, False),
    ],
)
def test_both_arms_have_identical_returns_and_only_the_denominator_changes(
    steps,
    turnover,
    impact,
    move,
):
    prices = _series(steps, turnover)
    with localcontext(prec=2):
        result = list(reviews(prices))
    assert result[:-1] == [Gap.WARMUP] * 60
    review = result[-1]
    assert review.gross == F(prices[-1].close_fen, prices[0].close_fen) < 1
    assert review.exit(control=False) is impact
    assert review.exit(control=True) is move


def test_exact_ties_and_flat_days_never_count_as_downside_dominance():
    seq = [Quote(10**6, 100)]
    for _ in range(3):
        opening = seq[-1].close_fen
        seq += [Quote(opening * 9 // 10, 100)] + [Quote(opening * 99 // 100, 100)] * 19
    review = list(reviews(seq))[-1]
    assert all(b.down_days == b.up_days == 1 for b in review.blocks)
    assert all(
        b.down_move == b.up_move == b.down_impact == b.up_impact == F(1, 10) for b in review.blocks
    )
    assert review.gross < 1 and not review.exit(control=False) and not review.exit(control=True)


@pytest.mark.parametrize("start", [1, 21, 41])
def test_each_individual_block_can_veto_the_sale(start):
    seq = _series()
    for i in range(start, start + 20, 2):
        seq[i] = replace(seq[i], amount_fen=10000000)
    review = list(reviews(seq))[-1]
    assert review.move and not review.impact
    for i in range(start, start + 20):
        seq[i] = replace(seq[i], close_fen=seq[start - 1].close_fen)
    assert list(reviews(seq))[-1] == Gap.ONE_SIDED


@pytest.mark.parametrize("first,cash", [(500, ".29"), (970, ".30")])
def test_cash_compounds_on_the_ex_date_even_when_price_plus_cash_would_show_a_loss(first, cash):
    seq = _series()
    seq[1] = Quote(first, 1000000, D(cash))
    review = list(reviews(seq))[-1]
    assert review.gross == F(970, 1000) * (1 + F(cash) * 100 / first) >= 1
    assert all(b.down_impact > b.up_impact and b.down_move > b.up_move for b in review.blocks)
    assert not review.exit(control=False) and not review.exit(control=True)


def test_rolling_windows_match_direct_recalculation_at_every_endpoint():
    seq = _series(steps=(-5, 1, 2, 0, -1, 1), count=106)
    seq[33] = replace(seq[33], cash_per_share=D(".01234567"))
    seq[71] = replace(seq[71], cash_per_share=D(".006"))
    for i, review in enumerate(list(reviews(seq))[60:], start=60):
        window = seq[i - 60 : i + 1]
        ratios = [
            (b.close_fen + 100 * F(b.cash_per_share)) / a.close_fen
            for a, b in zip(window[:-1], window[1:], strict=True)
        ]
        assert review.gross == prod(ratios)
        for j, block in enumerate(review.blocks):
            indices = range(j * 20, (j + 1) * 20)
            for sign, side in ((1, "up"), (-1, "down")):
                selected = [k for k in indices if sign * (ratios[k] - 1) > 0]
                assert getattr(block, side + "_days") == len(selected)
                assert getattr(block, side + "_move") == median(
                    abs(ratios[k] - 1) for k in selected
                )
                assert getattr(block, side + "_impact") == median(
                    abs(ratios[k] - 1) * 100 / window[k + 1].amount_fen for k in selected
                )


def test_gaps_are_not_skipped_and_turnover_is_required_in_the_control_too():
    seq = _series(count=83)
    seq[22] = None
    assert list(reviews(seq))[60:83] == [Gap.MISSING] * 23
    assert list(reviews(seq))[83].exit(control=True)
    seq[22] = Quote(989, None)
    assert list(reviews(seq))[60:82] == [Gap.MISSING] * 22
    assert list(reviews(seq))[82].exit(control=False)
    assert list(reviews(_series((1,))))[-1] == Gap.ONE_SIDED
    assert list(reviews(_series((0,))))[-1] == Gap.ONE_SIDED


@pytest.mark.parametrize(
    "terms", [(0, 100), (True, 100), (10, -1), (10, False), (10, 100, D("NaN"))]
)
def test_no_inexact_or_nonpositive_inputs(terms):
    with pytest.raises(ValueError, match="invalid"):
        Quote(*terms)


def _run(
    name,
    *,
    count=66,
    reject=False,
    defer=False,
    stress=False,
    amount=1000000,
    gap=False,
    wrong_cash=False,
    offset=0,
):
    _, batch, days = _launch(count=count)
    cfg = audit.study.ledger.Setup(name, 60, offset, False, stress)
    book = audit.AuditedBook(cfg, batch.funds)
    book.active = rule.policy(name)
    book.stocks = turnover.Ledger()
    series = _series(down_amount=amount, initial=1030)
    series.extend([Quote(1000, 1000000)] * (count - 62))
    if not wrong_cash:
        series[3] = replace(series[3], cash_per_share=D(".10"))
    if gap:
        series[24] = None
    decisions = list(reviews(series))
    if reject:
        batch.inputs.quotes[S, days[62]].open = D(9)
    if offset == 1:
        batch.policy.bands[S, days[2]] = ("test", D("11.33"), D("9.27"))
        batch.inputs.quotes[S, days[2]].low = D("9.27")
    for i, day in enumerate(days):
        scope = {}
        if i:
            point = series[i - 1]
            if point:
                batch.inputs.quotes[S, day].close = D(point.close_fen) / 100
            scope[S] = rule.Observation(point, None if point else "untrusted_bar", decisions[i - 1])
        market = batch.day(day)
        if defer and i == 61:
            market._limits[S] = None, None
        impact = rule.ImpactDay(day, days[i - 60] if i >= 60 else None, scope, "synthetic")
        picks = (S,) if i <= offset or i >= 62 else ()
        menu = Row(day=day, close=_Close(market, picks, {}), impact=impact)
        book.step(market, {name: menu})
        assert book.failure is None
    row = book.outcome(days)
    return row, turnover.by_symbol(book, row)[S]


@pytest.mark.parametrize("name", rule.ARMS)
@pytest.mark.parametrize("reject", [True, False])
@pytest.mark.parametrize("stress", [True, False])
def test_61_closes_are_required_and_failed_sales_do_not_reset_the_original_exit(
    name,
    reject,
    stress,
):
    row, stock = _run(name, reject=reject, stress=stress)
    journal = row["journal"]
    first, reentry = journal["entries"]
    (event,) = journal["exits"]
    assert first[1] == event["evidence"]["opened"] == event["evidence"]["first"]
    assert (event["signal"] - first[1]).days == 60
    assert (event["filled"][0] - event["signal"]).days == 1 + int(reject)
    assert reentry[0] == event["filled"][0] and reentry[1] > reentry[0]
    assert row["audit"]["exit_rejects"] == int(reject)
    assert row["audit"]["impact_reentries"] == 1 and row["audit"]["impact_evaluated"] == 1
    assert stock["dividend"] == 50 and stock["tax"] == 5 and stock["fills"] == 3
    assert event["reason"] == ("impact" if name == rule.NAME else "move")
    assert audit.base.report._values(audit.base.encoded(row), 65)["exit_fills"] == 1


def test_not_yet_held_missing_and_pending_sells_keep_shares():
    row, _ = _run(rule.NAME, count=62, offset=1)
    assert row["audit"]["impact_warmup"] == 60 and not row["journal"]["exits"]
    row, _ = _run(rule.CONTROL, gap=True)
    assert row["audit"]["impact_missing"] == 5 and not row["journal"]["exits"]
    row, stock = _run(rule.NAME, count=62)
    assert row["audit"]["exit_pending"] == 1 and stock["tax"] == 0 and stock["shares"] == 500


def test_unavailable_limit_is_a_deferred_intent_not_a_rejected_order():
    row, stock = _run(rule.NAME, defer=True)
    (event,) = row["journal"]["exits"]
    assert event["deferred"] == [event["signal"]]
    assert (event["filled"][0] - event["signal"]).days == 2
    assert row["audit"]["exit_orders"] == 1 and row["audit"]["exit_rejects"] == 0
    assert stock["fills"] == 3 and stock["tax"] == 5


def test_comparison_arms_diverge_only_after_the_same_matched_entry():
    left, _ = _run(rule.NAME, amount=10000000)
    right, _ = _run(rule.CONTROL, amount=10000000)
    assert left["journal"]["entries"][0] == right["journal"]["entries"][0]
    assert not left["journal"]["exits"] and len(right["journal"]["exits"]) == 1
    with pytest.raises(ValueError, match="settlement"):
        _run(rule.NAME, wrong_cash=True)
    with pytest.raises(ValueError, match="policy"):
        rule.policy("exit_daily")
