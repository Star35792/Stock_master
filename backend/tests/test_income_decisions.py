"""Decision dates, coverage and independent buy/hold/sell research paths."""

from dataclasses import replace
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    income_decisions as choices,
    income_report as report,
    income_study as study,
)
from scripts.research.income_decisions import demand, panel, risk
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _menus(batch):
    original, scores, confirmations = {}, {}, {}
    for day in DAYS:
        market = batch.day(day)
        queue = tuple(panel.Pick(s, market.industry(s), D(1), "income") for s in SYMBOLS)
        watch = {s: Row(volatility=D("0.02"), yield_score=Fraction(1, 20)) for s in SYMBOLS}
        close = study.selection.Close({"income": queue}, {}, watch, 8, 8, 0, "synthetic")
        original[day] = choices.pure.Menu(day, (), close, None)
        groups = tuple(panel.model.Rank(s, (1, 2, 3, 4), i, True) for i, s in enumerate(SYMBOLS))
        scores[day] = panel.FactorDay(day, queue[1:4], queue[:2], groups[:4], "0" * 64, 8, 8, ())
        confirmations[day] = demand.Signal(
            day,
            SYMBOLS,
            (-1, 2, 0, -2, 5, 0, -3, 3),
            (None,) * 8,
            "1" * 64,
        )
    return choices.combine(
        original,
        (scores, panel.evidence(scores)),
        (confirmations, demand._summary(confirmations, original)),
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (panel.NAME, SYMBOLS[1:4]),
        (panel.CONTROL, SYMBOLS[:2]),
        (panel.SCHEDULED, SYMBOLS[1:4]),
        (demand.NAME, SYMBOLS[1::3]),
        (demand.MATCHED, SYMBOLS[:3]),
        (risk.NAME, SYMBOLS),
    ],
)
def test_only_the_requested_rule_changes_the_purchase_and_journal(name, expected):
    _, batch = _book()
    menus, proof = _menus(batch)
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.MULTIFACTOR)
    book = books(cfg, batch.funds, trace=False)
    for day, menu in menus.items():
        book.step(batch.day(day), {name: menu})
        if day == DAYS[0]:
            assert not book.holdings
            assert set(x.symbol for x in book.pending) == set(expected)
    row = book.outcome(DAYS)
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    assert set(book.holdings) == set(expected)
    report._validate_note(study.encoded(row), study.encoded(note))
    choices.verify(menus, proof)
    if name == risk.NAME:
        assert len(row["journal"]["anchors"]) == 8
        note["stocks"][SYMBOLS[0]]["tax"] += D(1)
        with pytest.raises(ValueError, match="tax"):
            report._validate_note(row, note)


def test_source_and_session_counts_are_pinned_on_disk_and_in_memory(monkeypatch):
    _, batch = _book()
    menus, proof = _menus(batch)
    assert len(study.contract(study.MULTIFACTOR)["names"]) == 9
    with pytest.raises(ValueError, match="evidence"):
        choices.validate_proof(proof)
    monkeypatch.setattr(choices.pure.study.venue, "SAMPLE", len(DAYS))
    choices.validate_proof(proof)
    proof["demand"]["positive"] += 1
    with pytest.raises(ValueError, match="evidence"):
        choices.validate_proof(proof)
    with pytest.raises(ValueError, match="demand"):
        choices.verify(menus, proof)
    swapped = dict(menus)
    swapped[DAYS[0]] = replace(menus[DAYS[0]], factors=menus[DAYS[1]].factors)
    with pytest.raises(ValueError, match="rankings"):
        choices.verify(swapped, proof)
