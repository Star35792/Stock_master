"""Synthetic ordinary originals and complete OS books, without archive or market access."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import MappingProxyType as Frozen, SimpleNamespace as Row

import pytest

from scripts.research import (
    disclosed_stock_policy as annual,
    income_filing_exit as exits,
    income_materiality as rules,
    income_study as inc,
)
from tests.test_annual_peer_selection import A, B, _market
from tests.test_disclosed_stock_policy import SECTOR, _menu, _report

START = date(2025, 4, 1)
MASKED = "600900.SH"


def _weak(
    symbol=A, *, year=2024, day=START + timedelta(days=1), profit="90", cash="90", second="110"
):
    prior = {year - 1: {annual.PARENT: D(100), annual.CASH: D(100)}}
    if second is not None:
        prior[year - 2] = {annual.PARENT: D(second)}
    return _report(
        symbol,
        day=day,
        year=year,
        parent_holder_net_profit=D(profit),
        act_cash_flow_net=D(cash),
        prior=prior,
    )


def _run(
    variant,
    report,
    *,
    start=START,
    labels=None,
    choices=None,
    updates=None,
    originals=None,
    other=None,
    end=8,
    stress=False,
    offset=0,
    reject=False,
):
    days = [start + timedelta(days=i) for i in range(61)]
    symbol = report.symbol
    batch = _market(days)
    batch.inputs.events.clear()
    panel, menus = {}, {}
    for i, day in enumerate(days[:end]):
        if symbol != A:
            bar = batch.inputs.quotes[A, day]
            batch.inputs.quotes[symbol, day] = Row(**dict(vars(bar), symbol=symbol))
            batch.policy.status[symbol, day] = "normal"
            batch.policy.bands[symbol, day] = batch.policy.bands[A, day]
        label = (labels or {}).get(i, SECTOR)
        batch.inputs.industries[day][symbol] = label
        names = (choices or {}).get(i, (symbol,))
        close = _menu(day, {}, names=names, sector={symbol: label}).close
        current = (updates or {}).get(i, report)
        item = inc.filings.change(current) if current is not None else None
        src = (originals or {}).get(i, current)
        reports = {symbol: src} if src is not None else {}
        changes = {symbol: item} if item is not None else {}
        if other is not None:
            reports[other.symbol] = other
            changes[other.symbol] = inc.filings.change(other)
        panel[day] = Row(day=day, reports=Frozen(reports))
        menus[day] = inc.filings.Menu(day, (), close, None, Frozen(changes))
    if reject:
        batch.inputs.quotes[symbol, days[3]].open = D(9)
    setup = inc.audit.study.ledger.Setup(exits.ORDINARY, 60, offset, False, stress)
    book = inc.Books(inc.FILINGS)(setup, batch.funds, trace=True)
    if variant:
        book.active = rules.policy(variant, Frozen(panel))
    for day, menu in menus.items():
        picks, filings = menu.close["income"], dict(menu.filings)
        book.step(batch.day(day), {setup.name: menu})
        assert book.failure is None and menu.close["income"] is picks and menu.filings == filings
    row = book.outcome(days[:end])
    parsed = inc.audit.base.report._values(inc.encoded(row), end - 1)
    assert parsed["exit_fills"] == book.audit["exit_fills"]
    return book, row


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("profit,exits_os", [("94.99", True), ("95", False), ("95.01", False)])
def test_material_is_strict_and_does_not_require_second_prior(profit, exits_os, stress):
    report = _weak(profit=profit, second=None)
    _, row = _run("material", report, stress=stress)
    _, os = _run(None, report, stress=stress)
    assert row["audit"]["filing_comparable"] == 1 and not row["audit"].get("missing_second_prior")
    assert (row["path_sha256"] == os["path_sha256"]) is exits_os
    assert bool(row["journal"]["exits"]) is exits_os
    if exits_os:
        assert row["journal"] == os["journal"] and row["audit"] == os["audit"]


@pytest.mark.parametrize("below", [True, False])
def test_material_does_not_round_the_comparison_to_decimal_context_precision(below):
    profit = "94" + "9" * 28 + ".99" if below else "95" + "0" * 28
    report = replace(
        _weak(profit=profit),
        prior={2023: {annual.PARENT: D("1E30"), annual.CASH: D(100)}},
    )
    _, row = _run("material", report)
    assert bool(row["journal"]["exits"]) is below


def test_missing_prior_only_suppresses_that_issuer_on_a_shared_publication_day():
    _, row = _run("consecutive", _weak(second=None), other=_weak(B), choices={0: (A, B)})
    assert row["audit"]["missing_second_prior"] == 1
    assert row["audit"]["filing_comparable"] == 2
    (sale,) = row["journal"]["exits"]
    assert sale["symbol"] == B and sale["evidence"]["second_prior_profit"] == D(110)


@pytest.mark.parametrize("second", [None, "80", "100", "100.01"])
def test_consecutive_requires_only_the_original_second_profit_and_no_material_cutoff(second):
    book, row = _run("consecutive", _weak(profit="99.99", second=second))
    assert book.audit["missing_second_prior"] == int(second is None)
    assert book.audit["filing_comparable"] == 1
    if second == "100.01":
        (event,) = row["journal"]["exits"]
        assert event["evidence"]["second_prior_profit"] == D(second)
        assert event["evidence"]["prior_profit"] == 100
        assert event["reentry"]["day"] == START + timedelta(days=4)
    else:
        assert row["trades"] == 1 and not row["journal"]["exits"]


@pytest.mark.parametrize("variant", rules.VARIANTS)
def test_only_original_os_triggers_can_reach_a_filter(variant):
    report = _weak(second=None)
    for item, options in (
        (report, dict(offset=1)),
        (report, dict(labels={1: "银行Ⅱ"})),
        (report, dict(labels={2: None})),
        (replace(report, act_cash_flow_net=D(100)), {}),
        (replace(report, day=START), {}),
    ):
        book, row = _run(variant, item, **options)
        assert not row["journal"]["exits"] and not book.audit["missing_second_prior"]


@pytest.mark.parametrize("fault", ["day", "batch_id", "sha256", "profit", "cash", "prior", "none"])
def test_exit_fails_closed_on_different_original_or_fields(fault):
    original = _weak()
    mismatch = {
        "day": _weak(day=START),
        "batch_id": replace(original, batch_id=12),
        "sha256": replace(original, sha256="b" * 64),
        "profit": _weak(profit="89"),
        "cash": _weak(cash="99"),
        "prior": replace(original, prior={2023: {annual.PARENT: D(101), annual.CASH: D(100)}}),
        "none": None,
    }
    with pytest.raises(ValueError, match="unmatched ordinary"):
        _run("consecutive", original, originals={2: mismatch[fault]})


def test_reentry_checks_today_not_the_first_day_a_newer_report_was_seen():
    old = _weak(year=2023)
    new = _weak(day=START + timedelta(days=3), cash="101")
    choices = {i: () for i in range(3, 5)}
    book, row = _run("reentry", old, updates={4: new, 5: None, 6: new}, choices=choices)
    (event,) = row["journal"]["exits"]
    assert event["evidence"]["year"] == 2023 and event["filled"][0] == new.day
    assert event["reentry"]["signal"] == START + timedelta(days=6)
    assert row["audit"]["filing_reentries"] == 1 and book.holdings == {A: 500}


@pytest.mark.parametrize("fault", ["same", "weak", "today", "missing", "mismatch", "industry"])
def test_no_reentry_without_current_usable_evidence_and_ordinary_class(fault):
    old = _weak(year=2023)
    new = _weak(day=START + timedelta(days=3), cash="101")
    update = {
        "same": _weak(year=2023, cash="101"),
        "weak": _weak(),
        "today": _weak(day=START + timedelta(days=4), cash="101"),
        "missing": None,
    }.get(fault, new)
    changed = {4: replace(new, batch_id=17)} if fault == "mismatch" else None
    labels = {4: "银行Ⅱ"} if fault == "industry" else None
    book, row = _run("reentry", old, updates={4: update}, originals=changed, labels=labels, end=5)
    assert not book.pending and not book.holdings
    assert "reentry" not in row["journal"]["exits"][0]


def test_reentry_allows_other_symbols_and_rejected_sale_persists():
    book, row = _run("reentry", _weak(), reject=True, choices={4: (A, B)})
    (sale,) = row["journal"]["exits"]
    assert sale["orders"][0][-1] == "limit_down" and len(sale["orders"]) == 2
    assert sale["filled"][0] == START + timedelta(days=4)
    assert book.holdings == {B: 500} and "reentry" not in sale
    book, row = _run("consecutive", _weak(), end=3)
    assert len(book.pending) == row["audit"]["exit_pending"] == 1
    assert row["journal"]["exits"][0]["filled"] is None


@pytest.mark.parametrize("variant", ["omit21", "omit22", "omit_both"])
@pytest.mark.parametrize("year", [2021, 2022, 2023])
def test_post_hoc_omissions_apply_to_the_exact_symbol_and_fiscal_year(variant, year):
    start = date(year + 1, 4, 1)
    for symbol in (A, MASKED):
        original = _weak(symbol, year=year, day=start + timedelta(days=1), profit="99", second=None)
        _, row = _run(variant, original, start=start)
        suppressed = (
            symbol == MASKED
            and year in (2021, 2022)
            and variant in ("omit_both", f"omit{year % 100}")
        )
        assert bool(row["journal"]["exits"]) != suppressed
        assert row["audit"]["filing_comparable"] == 1


def test_unregistered_combination_is_rejected():
    with pytest.raises(ValueError, match="unknown"):
        rules.policy("material_reentry", {})
