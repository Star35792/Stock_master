"""Industry breadth is a close-only diagnostic on synthetic accounts."""

from collections import defaultdict
from decimal import Decimal as D, localcontext

import pytest

from scripts.research import income_study as study
from scripts.research.income_industry_risk import UNKNOWN, IndustryRisk
from tests.test_income_concentration import _account, _mark
from tests.test_income_holdings import DAYS, SYMBOLS, _book, _step


def _measure(*rows):
    book, original, industry = _account(), study.Concentration(), IndustryRisk()
    for positions, labels in rows:
        market = _mark(book, positions, labels, cash=5000, due=125)
        original.observe(book, market)
        with localcontext(prec=5):
            industry.observe(book, market)
    old = original.finish(book)
    with localcontext(prec=5):
        current = industry.finish(book)
    assert current["held_days"] == old["held_days"]
    assert current["unknown_industry_days"] == old["unknown_industry_days"]
    return current


def test_reclassification_uses_current_marks_and_excludes_cash_and_empty_days():
    held = dict(a=100, b=100, c=600)
    assert _measure(
        ({}, {}),
        (held, dict(a="X", b="X", c="Y")),
        (held, dict(a="Y", b="Y", c="Y")),
        (dict(a=100), dict(a="Y")),
        ({}, {}),
    ) == dict(
        held_days=3,
        unknown_industry_days=0,
        mean_industries=D(4) / 3,
        mean_effective_industries=D("1.2"),  # mean of 1.6, 1 and 1
        repeated_industry_days=2,
        redundant_stock_days=3,
    )


def test_each_extra_name_counts_once_but_multiple_repeated_sectors_count_one_day():
    row = _measure(
        (dict(a=50, b=50, c=100, d=100, e=100), dict(a=UNKNOWN, b="", d="X", e="X")),
    )
    assert row["repeated_industry_days"] == row["unknown_industry_days"] == 1
    assert row["redundant_stock_days"] == 3
    assert row["mean_effective_industries"] == row["mean_industries"] == 2


def test_cash_only_has_no_industry_observations():
    row = _measure(({}, {}), ({}, {}))
    assert row["mean_industries"] is row["mean_effective_industries"] is None
    assert row["held_days"] == row["unknown_industry_days"] == 0
    assert row["repeated_industry_days"] == row["redundant_stock_days"] == 0


@pytest.mark.parametrize("case", ["missing", "repeated", "mismatched", "reversed", "failed"])
def test_calendar_must_match_all_successful_closes(case):
    book, risk = _account(), IndustryRisk()
    day = _mark(book, {}, {}, cash=100)
    risk.observe(book, day)
    if case != "repeated":
        day = _mark(book, {}, {}, cash=100)
    if case == "mismatched":
        day.day = DAYS[2]
    if case == "reversed":
        book.days[-1] = day.day = DAYS[0]
    if case == "failed":
        book.failure = "unsettled"
    with pytest.raises(ValueError, match="industry"):
        if case != "missing":
            risk.observe(book, day)
        risk.finish(book)


@pytest.mark.parametrize("value", [1.0, D(0), D("NaN")])
def test_industry_values_require_positive_fixed_point_marks(value):
    book, risk = _account(), IndustryRisk()
    market = _mark(book, dict(a=100), dict(a="X"))
    book.prices["a"] = value
    with pytest.raises(ValueError, match="position"):
        risk.observe(book, market)


def test_post_mark_industry_observer_preserves_full_trades_audit_and_daily_hash():
    class Observed(study.Book):
        def _mark(self, market):
            equity = super()._mark(market)
            risk.observe(self, market)
            return equity

    risk = IndustryRisk()
    seed, batch = _book(name=study.HOLD)
    observed, original = (
        cls(seed.setup, batch.funds, trace=True, observations=defaultdict(dict))
        for cls in (Observed, study.Book)
    )
    for _ in DAYS:
        for book in (observed, original):
            _step(book, batch, SYMBOLS)
    assert observed.outcome(DAYS) == original.outcome(DAYS)
    assert observed.observations == original.observations
    row = risk.finish(observed)
    assert row["held_days"] == row["repeated_industry_days"] == len(DAYS) - 1
    assert row["redundant_stock_days"] == 4 * row["held_days"]
    assert row["mean_industries"] == row["mean_effective_industries"] == 4
