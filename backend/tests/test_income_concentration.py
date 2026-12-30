"""Close-only breadth diagnostics on synthetic books."""

from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from scripts.research import income_concentration as stats, lake_replay_audit as audit
from tests.test_mixed_cash_account import DAYS, S, environment


def _account():
    return Row(days=[], equity=[], stocks=Row(), failure=None)


def _mark(book, amounts, labels, *, cash=0, due=0):
    day = DAYS[len(book.days)]
    book.days.append(day)
    book.holdings = dict.fromkeys(amounts, 100)
    book.prices = {s: D(value) / 100 for s, value in amounts.items()}
    book.cash = D(cash)
    book.stocks.receivable = D(due)
    book.equity.append(D(sum(amounts.values()) + cash + due))
    return Row(day=day, industry=labels.get)


def test_held_means_exclude_waiting_days_and_cash_is_separate_from_receivables():
    c, book = stats.Concentration(), _account()
    c.observe(book, _mark(book, {}, {}, cash=1000))
    c.observe(
        book,
        _mark(
            book, dict.fromkeys("dcba", 200), dict(a="X", b="X", c="Y", d="Y"), cash=100, due=100
        ),
    )
    c.observe(book, _mark(book, dict(b=450, a=150), dict(a="Z", b="Z"), cash=400))
    c.observe(book, _mark(book, dict(b=450, a=150), {"a": stats.UNKNOWN}, cash=300, due=100))
    assert c.finish(book) == dict(
        held_days=3,
        mean_count=D(8) / 3,
        mean_effective=D("2.4"),
        peak_symbol_weight=D(".45"),
        peak_symbol="b",
        peak_symbol_day=DAYS[2],
        peak_industry_weight=D(".6"),
        peak_industry="Z",
        peak_industry_day=DAYS[2],
        symbol_over_days=2,
        industry_over_days=2,
        unknown_industry_days=1,
        mean_cash_weight=D(".45"),
        mean_receivable_weight=D(".05"),
    )


def test_peak_uses_earliest_close_then_lexical_tie_and_counts_days_once():
    c, book = stats.Concentration(), _account()
    for _ in range(2):
        c.observe(book, _mark(book, dict(b=500, a=500), dict(a="Y", b="X")))
    row = c.finish(book)
    assert row["peak_symbol"] == "a" and row["peak_industry"] == "X"
    assert row["peak_symbol_day"] == row["peak_industry_day"] == DAYS[0]
    assert row["symbol_over_days"] == row["industry_over_days"] == 2


def test_cash_only_has_no_effective_count_or_peak():
    c, book = stats.Concentration(), _account()
    c.observe(book, _mark(book, {}, {}, cash=100))
    row = c.finish(book)
    assert row["held_days"] == 0 and row["mean_cash_weight"] == 1
    assert row["mean_count"] is row["mean_effective"] is None
    assert all(v is None for k, v in row.items() if k.startswith("peak_"))


@pytest.mark.parametrize("problem", ["repeat", "skipped", "later", "early", "failed"])
def test_incomplete_or_misaligned_observations_are_rejected(problem):
    c, book = stats.Concentration(), _account()
    day = _mark(book, dict(a=300), dict(a="X"))
    if problem == "later":
        day.day = DAYS[1]
    if problem == "skipped":
        day = _mark(book, dict(a=300), dict(a="X"))
    with pytest.raises(ValueError, match="concentration"):
        c.observe(book, day)
        if problem == "repeat":
            c.observe(book, day)
        if problem == "early":
            _mark(book, dict(a=300), dict(a="X"))
        if problem == "failed":
            book.failure = "unsettled"
        c.finish(book)


@pytest.mark.parametrize("problem", ["float", "unbalanced", "short", "negative_cash"])
def test_fail_closed_on_invalid_positions_and_values(problem):
    c, book = stats.Concentration(), _account()
    market = _mark(book, dict(a=300), dict(a="X"))
    if problem == "float":
        book.prices["a"] = 3.0
    if problem == "unbalanced":
        book.equity[0] += D(".01")
    if problem == "short":
        book.holdings["a"] = -100
    if problem == "negative_cash":
        book.cash = D(-1)
        book.equity[0] -= 1
    with pytest.raises(ValueError):
        c.observe(book, market)


def test_real_post_mark_observation_keeps_audited_path_identical():
    class Observed(audit.AuditedBook):
        def _mark(self, market):
            equity = super()._mark(market)
            with localcontext(prec=5):
                c.observe(self, market)
            return equity

    c, batch = stats.Concentration(), environment()
    setup = audit.study.ledger.Setup("exit_daily", 60, 3, False, False)
    observed, reference = (cls(setup, batch.funds) for cls in (Observed, audit.AuditedBook))
    for day in DAYS:
        picks = (Row(symbol=S, industry="bank"),)
        menu = Row(day=day, close={"income": picks})
        for book in (observed, reference):
            book.step(batch.day(day), {"exit_daily": menu})
    stats_row = c.finish(observed)
    original = reference.outcome(DAYS)
    assert observed.outcome(DAYS) == original
    assert stats_row["held_days"] == len(DAYS) - original["flat_days"]
    assert stats_row["mean_count"] == stats_row["mean_effective"] == 1
    assert stats_row["peak_symbol"] == S and stats_row["peak_industry"] == "bank"
    assert abs(stats_row["mean_cash_weight"] + original["stock_exposure"] - 1) < D("1e-25")
