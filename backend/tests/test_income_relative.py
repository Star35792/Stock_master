"""Keep relative entry separate from historical risk and the existing cash account."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    income_relative as rules,
    income_report as report,
    income_study as study,
)
from scripts.research.income_relative import beta, impact, payout
from tests.test_income_holdings import DAYS, SYMBOLS, _book


def _inputs(days, batch, monkeypatch):
    monkeypatch.setattr(beta, "verify", lambda *args: None)
    monkeypatch.setattr(impact, "verify", lambda *args: None)
    menus, gates, prices = {}, {}, {}
    for i, d in enumerate(days):
        queue = tuple(
            rules.pure.orders.rank.Pick(s, batch.day(DAYS[0]).industry(s), D(1), "income")
            for s in SYMBOLS
        )
        close = study.selection.Close({"income": queue}, {}, {}, 8, 8, 0, "test")
        menus[d] = rules.pure.Menu(d, (), close, None)
        negative = tuple(replace(p, z=D(-1)) for p in queue[:2])
        gates[d] = Row(day=d, queues={beta.NAME: negative, beta.CONTROL: queue[2:4]})
        prices[d] = impact.ImpactDay(d, days[i - 60] if i >= 60 else None, {}, "")
    return menus, (gates, {}), (prices, {})


@pytest.mark.parametrize("name", rules.ARMS)
def test_new_gate_may_buy_a_falling_stock_and_payout_policies_keep_h(name, monkeypatch):
    _, batch = _book()
    args = _inputs(DAYS, batch, monkeypatch)
    menus, _ = rules.combine(*args)
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.RELATIVE)
    book = books(cfg, batch.funds, trace=False)
    for d, m in menus.items():
        assert m.close is args[0][d].close
        assert m.values()[-2:] == tuple(m.market_gate.queues.values())
        book.step(batch.day(d), {name: m})
    row = book.outcome(DAYS)
    assert "blocked" not in row and not row["journal"]["exits"]
    if name in beta.ARMS:
        assert tuple(book.holdings) == tuple(
            p.symbol for p in menus[DAYS[0]].market_gate.queues[name]
        )
    else:
        assert set(book.holdings) == set(SYMBOLS)
        assert row["journal"]["payout_received"] == row["stock_gross"] == 500 * D("0.10")
        assert row["audit"]["payout_missing"] == 1
        assert not row["journal"]["refills"]
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))


def test_reset_can_only_see_the_available_prior_sixty_sessions(monkeypatch):
    _, batch = _book()
    days = [DAYS[0] + timedelta(days=i) for i in range(90)]
    menus, gates, prices = _inputs(days, batch, monkeypatch)
    joint, proof = rules.combine(menus, gates, prices)
    for i, day in enumerate(days):
        assert joint[day].impact is prices[0][day]
        assert [p.day for p in joint[day].impact_window] == days[max(0, i - 60) : i + 1]
    changed = replace(joint[days[60]], impact_window=joint[days[61]].impact_window)
    with pytest.raises(ValueError, match="misaligned"):
        rules.verify({**joint, days[60]: changed}, proof)
    with pytest.raises(ValueError, match="calendars"):
        rules.combine(dict(reversed(menus.items())), gates, prices)
    with pytest.raises(ValueError, match="unexpected"):
        rules.validate_proof({"beta": {}})
    with pytest.raises(ValueError, match="unknown"):
        rules.policy(study.HOLD)


def test_both_relative_arms_require_their_own_matched_controls():
    assert len(study.RELATIVE.settings) * 7 == 7840
    assert study.contract(study.RELATIVE)["research_only"] is True
    required, pairs = report._comparisons(study.RELATIVE.version)
    assert required == {
        beta.NAME: (study.BASE, study.HOLD, beta.CONTROL),
        payout.NAME: (study.BASE, study.HOLD, payout.CONTROL),
    }
    assert len(set(pairs)) == len(pairs) == 9
    assert (beta.CONTROL, study.HOLD) in pairs and (payout.CONTROL, study.HOLD) in pairs
