"""Link verified annual observations to actual close decisions and sale accounting."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import MappingProxyType, SimpleNamespace as Row

import pytest

from scripts.research import (
    income_filings as filings,
    income_report as report,
    income_study as study,
)
from tests.test_income_holdings import DAYS, SYMBOLS, _book

bank, annual = filings.bank, filings.ordinary
S, T = SYMBOLS[:2]
FIRM = annual.Observation(
    S,
    2024,
    DAYS[1],
    1,
    "a" * 64,
    D(200),
    D(8),
    D(7),
    D(30),
    {2023: {annual.PARENT: D(9), annual.CASH: D(31)}},
)
BANK = bank.Observation(
    T,
    2024,
    DAYS[1],
    2,
    "b" * 64,
    D(8),
    D(9),
    D("1.3"),
    D("1.2"),
    D(180),
    D(190),
)


@pytest.mark.parametrize(
    "item",
    [
        replace(FIRM, revenue=None),
        replace(FIRM, adjusted_parent_profit=None),
        replace(FIRM, act_cash_flow_net=D()),
        replace(FIRM, parent_holder_net_profit=D(-1)),
        replace(FIRM, prior={2022: FIRM.prior[2023]}),
        replace(FIRM, prior={2023: {annual.CASH: D(31)}}),
        replace(FIRM, prior={2023: {annual.PARENT: D(9), annual.CASH: D(-1)}}),
        replace(BANK, prior_parent_holder_net_profit=D()),
        replace(BANK, provision_coverage_ratio=None),
        replace(BANK, prior_provision_coverage_ratio=None),
        replace(BANK, npl_ratio=None),
    ],
)
def test_incomplete_or_nonpositive_pairs_do_not_change_the_book(item):
    assert filings.change(item) is None


@pytest.mark.parametrize(
    "item,down,confirmed",
    [
        (FIRM, True, True),
        (replace(FIRM, act_cash_flow_net=D(31)), True, False),
        (replace(FIRM, parent_holder_net_profit=D(9)), False, False),
        (BANK, True, True),
        (replace(BANK, prior_npl_ratio=D("1.3")), True, False),
        (replace(BANK, prior_npl_ratio=D(2)), True, False),
        (replace(BANK, parent_holder_net_profit=D(11)), False, False),
    ],
)
def test_two_strict_changes_from_one_original(item, down, confirmed):
    event = filings.change(item)
    assert (event.symbol, event.sha256, event.batch_id) == (item.symbol, item.sha256, item.batch_id)
    assert (event.profit_down, event.confirmed) == (down, confirmed)


def test_amounts_and_rates_are_fixed_point_and_cannot_be_mixed():
    with pytest.raises(TypeError):
        filings.change(Row())
    with pytest.raises(ValueError, match="mixed"):
        replace(filings.change(FIRM), npl_pct=D(2))
    with pytest.raises(ValueError, match="finite"):
        replace(filings.change(FIRM), prior_profit=9)
    with pytest.raises(ValueError, match="positive"):
        replace(filings.change(FIRM), cash=D())
    with pytest.raises(ValueError, match="percentage"):
        replace(filings.change(BANK), npl_pct=D(101))


def _menus(batch, items):
    result = {}
    for day in DAYS:
        labels = batch.inputs.industries[day]
        labels[S] = sorted(annual.ORDINARY)[0]
        labels[T] = sorted(bank.BANKS)[0]
        queue = tuple(filings.pure.orders.rank.Pick(s, labels[s], D(1), "income") for s in SYMBOLS)
        close = study.selection.Close({"income": queue}, {}, {}, 8, 8, 0, "synthetic")
        reports = MappingProxyType({i.symbol: filings.change(i) for i in items if i.day < day})
        result[day] = filings.Menu(day, (), close, None, reports)
    return result


@pytest.mark.parametrize("name", filings.ARMS)
def test_only_selected_sector_changes_and_all_exits_settle(name):
    _, batch = _book()
    sale = name in filings.exits.ARMS
    when = DAYS[1] if sale else DAYS[0] - timedelta(days=1)
    menus = _menus(batch, [replace(item, day=when) for item in (FIRM, BANK)])
    cfg = study.audit.study.ledger.Setup(name, 60, 0, False, False)
    books = study.Books(study.FILINGS)
    book = books(cfg, batch.funds, trace=False)
    affected = T if "bank" in name else S
    for d, menu in menus.items():
        book.step(batch.day(d), {name: menu})
    row = book.outcome(DAYS)
    assert "blocked" not in row
    assert isinstance(book.stocks, study.turnover.Ledger) is sale
    if sale:
        assert row["audit"]["filing_reentries"] == 1
        (event,) = row["journal"]["exits"]
        assert event["symbol"] == affected
        assert event["signal"] == DAYS[2] and event["filled"][0] == DAYS[3]
        assert event["reentry"]["day"] > event["filled"][0]
    else:
        assert not row["journal"]["exits"] and set(book.holdings) == set(SYMBOLS) - {affected}
    note = books.observations[str(DAYS[0]), str(DAYS[-1])][cfg]
    report._validate_note(study.encoded(row), study.encoded(note))


def test_report_proof_rejects_revisions_staleness_and_different_calendars(monkeypatch):
    _, batch = _book()
    menus = _menus(batch, (FIRM, BANK))
    monkeypatch.setattr(filings.audit.study.venue, "SAMPLE", len(DAYS))
    proof = filings._summary(menus)
    filings.verify(menus, proof)
    assert proof["counts"]["ordinary"]["confirmed_years"] == 1
    assert proof["counts"]["bank"]["confirmed"] == len(menus) - 2
    with pytest.raises(ValueError, match="contract"):
        filings.validate_proof(dict(proof, pit_verified=True))
    with pytest.raises(ValueError, match="price menu"):
        filings.combine(menus, dict(reversed(menus.items())), menus)
    with pytest.raises(ValueError, match="annual filing_provenance"):
        filings._pinned("ordinary", dict(filing_sha256="0" * 64))
    first = menus[DAYS[2]]
    absent = replace(first, filings=MappingProxyType({}))
    with pytest.raises(ValueError, match="changed annual"):
        filings.verify({**menus, DAYS[2]: absent}, proof)
    with pytest.raises(ValueError, match="invalid annual observation"):
        filings._summary({**menus, DAYS[1]: replace(first, day=DAYS[1])})
    replacement = replace(filings.change(FIRM), sha256="f" * 64)
    altered = replace(first, filings=MappingProxyType({S: replacement}))
    with pytest.raises(ValueError, match="multiple editions"):
        filings._summary({**menus, DAYS[2]: altered})


def test_registered_double_weakness_rules_compare_both_controls_and_own_peer():
    assert len(study.FILINGS.settings) * 7 == 12_320
    assert study.contract(study.FILINGS)["research_only"] is True
    required, pairs = report._comparisons(study.FILINGS.version)
    assert len(pairs) == len(set(pairs)) == 17 and len(required) == 4
    for main, peer in filings.PAIRS:
        assert required[main] == (study.BASE, study.HOLD, peer)
        assert (main, peer) in pairs and (peer, study.HOLD) in pairs


def test_annual_originals_loaded_between_two_pinned_snapshots(monkeypatch):
    calls = []

    @contextmanager
    def reader():
        calls.append("open")
        yield study.SNAPSHOT
        calls.append("close")

    monkeypatch.setattr(study.lake_market, "snapshot", reader)
    monkeypatch.setattr(study.audit, "inputs", lambda: ("history", "menus"))
    monkeypatch.setattr(study.audit, "run", lambda prepared: calls.append("control"))
    monkeypatch.setattr(filings, "inputs", lambda menus: calls.append(menus))
    monkeypatch.setattr(study, "replay", lambda *args, **kw: calls.append("candidate"))
    study.run(study.FILINGS)
    assert calls == ["open", "control", "close", "menus", "open", "candidate", "close"]
