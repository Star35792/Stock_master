"""A new annual comparison reuses the original daily filings, not its sell decisions."""

from dataclasses import replace

import pytest

from scripts.research import income_report as report, income_study as study
from scripts.research.income_filings import growth
from tests.test_income_growth_switch import BACKUP, NEW, _run


@pytest.mark.parametrize("name", growth.ARMS)
@pytest.mark.parametrize("stress", [False, True])
def test_first_replacement_and_tax_reconcile_after_encoding(name, stress):
    book, row = _run(name, stress=stress)
    encoded = study.encoded(row)
    journal = encoded["journal"]
    (sale,) = journal["exits"]
    (purchase,) = journal["switches"]
    assert sale["evidence"]["target"] == NEW
    assert purchase["symbol"] == (BACKUP if name == growth.ORDINARY_QUEUE else NEW)
    assert purchase["hit"] == (name != growth.ORDINARY_QUEUE)
    assert sale["filled"][0] == purchase["signal"] < purchase["opened"]
    assert purchase["status"] == "filled"
    assert purchase["tax"] == encoded["tax"]
    assert study.turnover.by_symbol(book, row)[purchase["symbol"]]["shares"] > 0


def test_projected_reports_are_shared_but_growth_is_separately_frozen():
    assert study.FILINGS.signals is study.GROWTH.signals is study.filings
    assert not set(study.FILINGS.arms) & set(study.GROWTH.arms)
    assert len(study.GROWTH.settings) * 7 == 6720
    contract = study.contract(study.GROWTH)
    assert contract["research_only"] and not contract["pit_verified"]
    assert not contract["automatic_promotion"]
    for name in growth.ARMS:
        assert name in study.ROTATING
        assert study.GROWTH.signals.policy(name).name == name
    with pytest.raises(ValueError, match="unknown"):
        study.contract(replace(study.GROWTH, arms=study.FILINGS.arms))


def test_growth_must_beat_priority_and_secondary_evidence_controls_separately():
    primary, comparisons = report._comparisons(study.GROWTH.version)
    refs = (study.BASE, study.HOLD, growth.ORDINARY_QUEUE, growth.PROFIT)
    assert primary == {growth.NAME: refs}
    assert len(set(comparisons)) == len(comparisons) == 9
    assert all((growth.NAME, ref) in comparisons for ref in refs)
    assert all((n, ref) in comparisons for n in growth.ARMS for ref in refs[:2])
