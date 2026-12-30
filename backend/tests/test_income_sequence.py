"""Check the fifth preregistered comparisons on the same synthetic cash account."""

import sys
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    income_report as report,
    income_sequence as sequence,
    income_study as study,
)
from scripts.research.income_sequence import lowvol, opportunity
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _menus(batch):
    menus, variants = {}, {}
    for day in DAYS:
        market = batch.day(day)
        picks = tuple(
            sequence.pure.orders.rank.Pick(s, market.industry(s), D(1), "income") for s in SYMBOLS
        )
        close = study.selection.Close(
            {"income": picks}, {}, {}, len(picks), len(picks), 0, "synthetic"
        )
        menus[day] = sequence.pure.Menu(day, (), close, None)
        variants[day] = Row(
            day=day,
            original=SYMBOLS,
            queues={name: picks[2 * i : 2 * i + 2] for i, name in enumerate(lowvol.ARMS)},
        )
    return menus, variants


@pytest.mark.parametrize("name", sequence.ARMS)
def test_sequential_buys_do_not_change_the_opportunity_queue(name, monkeypatch):
    _, batch = _book()
    menus, variants = _menus(batch)
    proof = {"input": "synthetic"}
    seen = []
    monkeypatch.setattr(lowvol, "verify", lambda data, evidence: seen.append((data, evidence)))
    joint, verified = sequence.combine(menus, (variants, proof))
    assert verified is proof and seen == [(variants, proof)]
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.SEQUENCE)
    book = books(cfg, batch.funds, trace=False)
    for day, menu in joint.items():
        assert menu.values()[-3:] == tuple(variants[day].queues.values())
        assert menu.close is menus[day].close
        book.step(batch.day(day), {name: menu})
    row = book.outcome(DAYS)
    if name in opportunity.ARMS:
        assert isinstance(book.stocks, study.turnover.Ledger)
        assert set(book.holdings) == set(SYMBOLS)
        assert row["audit"]["opportunity_full_closes"] == len(DAYS) - 1
    else:
        expected = variants[DAYS[0]].queues[name]
        assert set(book.holdings) == {p.symbol for p in expected}
    assert not row["journal"]["exits"]
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))


def test_crossed_shortlists_extra_days_and_stale_scores_fail():
    _, batch = _book()
    menus, variants = _menus(batch)
    with pytest.raises(ValueError, match="calendar"):
        sequence.combine(menus, (dict(reversed(variants.items())), {}))
    day = DAYS[0]
    variants[day].original = SYMBOLS[::-1]
    with pytest.raises(ValueError, match="shortlist"):
        sequence.combine(menus, (variants, {}))
    stale = sequence.Menu(day, (), menus[day].close, None, variants[DAYS[1]])
    with pytest.raises(ValueError, match="misaligned"):
        sequence.policy(lowvol.NAME).decide(None, batch.day(day), stale, D(50000))
    with pytest.raises(ValueError, match="unknown"):
        sequence.policy(study.HOLD)
    with pytest.raises(ValueError, match="unknown"):
        study.contract(replace(study.SEQUENCE, signals=None))


def test_registered_sequence_includes_the_same_coverage_and_momentum_comparisons():
    assert len(study.SEQUENCE.settings) * 7 == 8960
    assert study.contract(study.SEQUENCE)["research_only"] is True
    required, pairs = report._comparisons(study.SEQUENCE.version)
    assert required == {
        lowvol.NAME: (study.BASE, study.HOLD, lowvol.CONTROL, lowvol.SHORT),
        opportunity.NAME: (study.BASE, study.HOLD, opportunity.CONTROL),
    }
    assert (lowvol.CONTROL, study.HOLD) in pairs
    assert (lowvol.SHORT, lowvol.CONTROL) in pairs
    assert (opportunity.CONTROL, study.HOLD) in pairs


@pytest.mark.parametrize("design", study.registered())
def test_cli_preserves_previous_receipt_selection(design, monkeypatch):
    argv = ["income_report", "--read", "stamp", "hash"]
    if design is not study.BREADTH:
        argv.append("--" + design.label.removeprefix("income-"))
    monkeypatch.setattr(sys, "argv", argv)
    seen = []
    monkeypatch.setattr(study, "read", lambda *args: seen.append(args))
    monkeypatch.setattr(
        report, "summarize", lambda _: {"contract": {}, "body_sha256": "", "decisions": {}}
    )
    report.main()
    assert seen == [("stamp", "hash", design)]
