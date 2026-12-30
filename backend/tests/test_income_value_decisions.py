"""Isolate the fourth research protocol from previous portfolios and accounts."""

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    income_report as report,
    income_study as study,
    income_value_decisions as choices,
)
from scripts.research.income_value_decisions import impact, valuation
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _data(batch):
    menus, prices, moves = {}, {}, {}
    for day in DAYS:
        market = batch.day(day)
        queue = tuple(
            choices.pure.orders.rank.Pick(s, market.industry(s), D(1), "income") for s in SYMBOLS
        )
        menus[day] = choices.pure.Menu(day, (), {"income": queue}, None)
        prices[day] = Row(
            day=day,
            original=SYMBOLS,
            queues={name: queue[2 * i : 2 * i + 2] for i, name in enumerate(valuation.ARMS)},
            missing={name: (SYMBOLS[2 * i],) for i, name in enumerate(valuation.ARMS)},
        )
        moves[day] = Row(day=day)
    return menus, prices, moves


@pytest.mark.parametrize("name", valuation.ARMS)
@pytest.mark.parametrize("reject", [False, True])
def test_missing_year_ends_are_disclosed_only_when_the_purchase_fills(name, reject):
    _, batch = _book()
    menus, prices, moves = _data(batch)
    start = 2 * valuation.ARMS.index(name)
    symbol = SYMBOLS[start]
    if reject:
        for day in DAYS[1:]:
            batch.inputs.quotes[symbol, day].open = D(11)
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.VALUATION)
    book = books(cfg, batch.funds, trace=False)
    for day, m in menus.items():
        menu = choices.Menu(day, m.old, m.close, m.previous, prices[day], moves[day])
        assert menu.values()[-4:] == tuple(prices[day].queues.values())
        book.step(batch.day(day), {name: menu})
    row = book.outcome(DAYS)
    assert set(book.holdings) == set(SYMBOLS[start + int(reject) : start + 2])
    assert row["journal"]["unvalued"] == ([] if reject else [(DAYS[0], symbol)])
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))
    row["audit"]["unvalued_entries"] += 1
    with pytest.raises(ValueError, match="unvalued"):
        report._validate_note(row, note)


def test_changed_calendar_and_unexpected_evidence_are_rejected():
    _, batch = _book()
    menus, prices, moves = _data(batch)
    altered = dict(moves)
    altered[DAYS[0]] = moves[DAYS[1]]
    with pytest.raises(ValueError, match="wrong date"):
        choices.combine(menus, (prices, {}), (altered, {}))
    altered.pop(DAYS[0])
    with pytest.raises(ValueError, match="calendars"):
        choices.combine(menus, (prices, {}), (altered, {}))
    changed = dict(prices)
    changed[DAYS[1]] = Row(day=DAYS[1], original=SYMBOLS[:-1])
    with pytest.raises(ValueError, match="queue"):
        choices.combine(menus, (changed, {}), (moves, {}))
    with pytest.raises(ValueError, match="evidence"):
        choices.validate_proof({"impact": {}})
    with pytest.raises(ValueError, match="unknown income"):
        study.contract(replace(study.VALUATION, signals=None))


def test_mechanism_controls_come_in_addition_to_both_investable_references():
    assert len(study.contract(study.VALUATION)["names"]) == 9
    assert len(study.VALUATION.settings) == 1440
    required, pairs = report._comparisons(study.VALUATION.version)
    assert required == {
        valuation.NAME: (
            study.BASE,
            study.HOLD,
            valuation.CONTROL,
            valuation.PRICE,
            valuation.LATEST,
        ),
        impact.NAME: (study.BASE, study.HOLD, impact.CONTROL),
    }
    assert (valuation.CONTROL, study.HOLD) in pairs
    assert (impact.CONTROL, study.HOLD) in pairs
    for design in study.registered():
        required, pairs = report._comparisons(design.version)
        assert len(pairs) == len(set(pairs))
        assert all((name, ref) in pairs for name, refs in required.items() for ref in refs)
        assert all(name in design.names and ref in design.names for name, ref in pairs)


def test_valuation_controls_reuse_and_restore_the_original_observations():
    prior = {"calendar_sha256": "test", "notes": [{"prior": True}, None, {}]}
    new = [{"prior": True}, None, {"new": True}]
    group = {"calendar_sha256": "test"}
    group["notes"] = study._notes(new, group, prior, 2, study.VALUATION)
    assert group["notes"] == new[2:]
    assert study.restore_notes(group, prior, 2, study.VALUATION) == new
    new[1] = {"not_completed": True}
    with pytest.raises(ValueError, match="observations"):
        study._notes(new, group, prior, 2, study.VALUATION)


@pytest.mark.parametrize("name", impact.ARMS)
def test_impact_rules_buy_from_the_original_list_and_wait_for_own_history(name):
    _, batch = _book()
    menus, prices, moves = _data(batch)
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.VALUATION)
    book = books(cfg, batch.funds, trace=False)
    for day, m in menus.items():
        moves[day].rows = {s: (None, "no_observation", None) for s in SYMBOLS}
        menu = choices.Menu(day, m.old, m.close, m.previous, prices[day], moves[day])
        book.step(batch.day(day), {name: menu})
    row = book.outcome(DAYS)
    assert set(book.holdings) == set(SYMBOLS)
    assert row["audit"]["impact_warmup"] == 8 * (len(DAYS) - 1)
    assert not row["journal"]["exits"]
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))
