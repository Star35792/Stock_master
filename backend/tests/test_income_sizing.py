"""The sizing books must not change the H names or lose partial-sale costs."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.strategies.income_impact import Gap, Quote
from scripts.research import income_report as report, income_sizing as sizing, income_study as study
from scripts.research.income_sizing import impact, resize
from tests.test_income_holdings import DAYS, SYMBOLS, _book
from tests.test_income_resizing import HIGH, LOW, MID


def _inputs(n=64):
    days = [DAYS[0] + timedelta(days=i) for i in range(n)]
    menus, prices = {}, {}
    for i, d in enumerate(days):
        menus[d] = sizing.pure.Menu(d, (), {}, None)
        price = Quote(1000 + i, 1000)
        rows = {s: impact.Observation(price, None, Gap.ONE_SIDED) for s in SYMBOLS}
        if i == 2:
            rows[SYMBOLS[0]] = impact.Observation(None, "blocked_status", Gap.MISSING)
        prices[d] = impact.ImpactDay(d, days[i - 60] if i >= 60 else None, rows, "abc")
    return days, menus, prices


def test_series_does_not_pull_a_missing_stock_forward_or_cross_a_gap(monkeypatch):
    days, menus, prices = _inputs()
    monkeypatch.setattr(impact, "verify", lambda *a: None)
    monkeypatch.setattr(sizing, "validate_proof", lambda *_: None)
    joint, proof = sizing.combine(menus, (prices, {}))
    sizing.verify(joint, proof)
    assert len(joint[days[59]].series) == 0
    assert len(joint[days[60]].series) == 7
    assert len(joint[days[62]].series) == 7
    assert len(joint[days[63]].series) == 8
    assert joint[days[-2]].series[SYMBOLS[1]].close_fen == 1062
    assert proof["sizing"]["complete"] == 29
    with pytest.raises(ValueError, match="sizing observations"):
        sizing.verify({**joint, days[-1]: replace(joint[days[-1]], series={})}, proof)
    with pytest.raises(ValueError, match="calendars"):
        sizing.combine(dict(reversed(menus.items())), (prices, {}))
    stale = prices[days[-1]]._replace(rows={})
    with pytest.raises(ValueError, match="history"):
        sizing.combine(menus, ({**prices, days[-1]: stale}, {}))


@pytest.mark.parametrize("arm", resize.ARMS)
@pytest.mark.parametrize("stress", [False, True])
def test_partial_sales_and_purchases_reconcile_after_encoding(arm, stress):
    _, batch = _book()
    cfg = study.audit.study.ledger.Setup(arm, 60, 0, False, stress)
    books = study.Books(study.SIZING)
    book = books(cfg, batch.funds, trace=False)
    assert isinstance(book.stocks, study.turnover.Ledger)
    days = DAYS[:8]
    for i, d in enumerate(days):
        market = batch.day(d)
        picks = tuple(
            sizing.pure.orders.rank.Pick(s, market.industry(s), D(1), "income") for s in SYMBOLS
        )
        close = study.selection.Close({"income": picks}, {}, {}, 8, 8, 0, "synthetic")
        rate = (MID, HIGH, LOW, MID, MID, HIGH, MID, LOW)[i]
        series = {s: sizing.Series(1000, (rate, -rate) * 30) for s in SYMBOLS}
        actions = batch.inputs.events.get(d, {})
        rows = {
            s: impact.Observation(
                Quote(1000, 1000, actions[s].cash_per_share if s in actions else D()),
                None,
                Gap.ONE_SIDED,
            )
            for s in SYMBOLS
        }
        tape = impact.ImpactDay(d, d - timedelta(days=60), rows, "synthetic")
        menu = sizing.Menu(d, (), close, None, tape, series)
        book.step(market, {arm: menu})
    outcome = book.outcome(days)
    row = study.encoded(outcome)
    note = study.encoded(books.observations[str(days[0]), str(days[-1])][cfg])
    report._validate_note(row, note)
    assert len(book.holdings) == 8 and len(row["journal"]["entries"]) == 8
    if arm in (resize.CUT, resize.NAME):
        assert D(row["tax"]) == D("2.00")
    if arm != resize.CONTROL:
        with pytest.raises(ValueError, match="full entries"):
            study.turnover.by_symbol(book, outcome)
        row["journal"]["resizes"][0]["quantity"] = 0
        with pytest.raises(ValueError, match="sizing trade"):
            report._validate_note(row, note)


def test_size_plan_orders_single_sides_before_joint_and_keeps_all_comparisons():
    assert len(study.SIZING.settings) * 7 == 7840
    assert study.contract(study.SIZING)["research_only"] is True
    required, pairs = report._comparisons(study.SIZING.version)
    assert required == {
        resize.NAME: (study.BASE, study.HOLD, resize.ADD, resize.CUT, resize.CONTROL)
    }
    assert len(pairs) == len(set(pairs)) == 12
    assert pairs.index((resize.CUT, study.HOLD)) < pairs.index((resize.NAME, study.HOLD))
    assert all((resize.NAME, ref) in pairs for ref in required[resize.NAME])
