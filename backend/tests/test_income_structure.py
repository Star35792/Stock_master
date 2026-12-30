"""Exercise the frozen volume strategies through the same daily stock account as H."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from scripts.research import (
    income_report as report,
    income_structure as signals,
    income_study as study,
)
from scripts.research.income_structure import panel, pure, rules
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _inputs(batch, monkeypatch):
    monkeypatch.setattr(panel, "SAMPLE", len(DAYS))
    daily, menus = {}, {}
    for i, day in enumerate(DAYS):
        picks = tuple(
            pure.orders.rank.Pick(s, batch.day(day).industry(s), D(1), "income") for s in SYMBOLS
        )
        close = study.selection.Close({"income": picks}, {}, {}, 8, 8, 0, "synthetic")
        menus[day] = pure.Menu(day, (), close, None)
        rows = {
            s: panel.model.Structure(
                signed_r2_20=D(-1) if i == 1 else D(1),
                trend_deviation_20=D("-0.01"),
                range_ratio_10_20=D("0.8"),
                close_location=D("0.2"),
                high_volume_stall=i == 1 and j == 2,
                quiet_pullback=i == 0 and j == 1,
                volume_breakout_20=i == 0 and j == 3,
                breakout_retest_5=i == 0 and j == 2,
            )
            for j, s in enumerate(SYMBOLS)
        }
        daily[day] = panel.StructureDay(day, day - timedelta(days=35), rows, {}, "1" * 64)
    return menus, daily, panel._summary(daily, menus)


@pytest.mark.parametrize("name", rules.ARMS)
def test_each_volume_policy_uses_only_h_names_and_keeps_a_balanced_ledger(monkeypatch, name):
    _, batch = _book()
    menus, daily, proof = _inputs(batch, monkeypatch)
    joint, receipt = signals.combine(menus, (daily, proof))
    assert receipt["sessions"] == len(DAYS)
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.STRUCTURE)
    book = books(cfg, batch.funds, trace=False)
    for day, menu in joint.items():
        assert menu.close is menus[day].close
        assert menu.values() == menus[day].values()
        book.step(batch.day(day), {name: menu})
    row = book.outcome(DAYS)
    assert "blocked" not in row
    journal = row["journal"]
    expected = {
        rules.PULLBACK: SYMBOLS[1:3],
        rules.MATCHED: SYMBOLS[:2],
        rules.BREAKOUT: SYMBOLS[3:4],
    }.get(name, SYMBOLS)
    first = tuple(s for _, d, s, *_ in journal["entries"] if d == DAYS[1])
    assert first == expected
    assert [x["symbol"] for x in journal["exits"]] == ([SYMBOLS[2]] if name in rules.EXIT else [])
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))


def test_a_date_or_signal_substitution_cannot_preserve_the_proof(monkeypatch):
    _, batch = _book()
    menus, daily, proof = _inputs(batch, monkeypatch)
    with pytest.raises(ValueError, match="calendars"):
        signals.combine(menus, (dict(reversed(daily.items())), proof))
    del daily[DAYS[-1]].rows[SYMBOLS[0]]
    with pytest.raises(ValueError, match="scope"):
        signals.combine(menus, (daily, proof))


def test_retracement_and_stall_must_beat_both_bases_and_their_own_controls():
    assert len(study.STRUCTURE.settings) * 7 == 10080
    assert study.contract(study.STRUCTURE)["research_only"]
    required, pairs = report._comparisons(study.STRUCTURE.version)
    assert required == {
        rules.PULLBACK: (study.BASE, study.HOLD, rules.WINDOW, rules.MATCHED, rules.BREAKOUT),
        rules.SELL: (study.BASE, study.HOLD, rules.STALL),
    }
    assert len(set(pairs)) == len(pairs) == 17
    for name in rules.ARMS:
        assert (name, study.HOLD) in pairs and (name, study.BASE) in pairs
        assert (name in study.ROTATING) == (name in rules.EXIT)
        assert all((name, other) in pairs for other in required.get(name, ()))
