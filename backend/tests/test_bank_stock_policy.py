"""Synthetic bank observations and B menu perturbations only."""

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from scripts.research import bank_stock_policy as p
from tests.test_disclosed_stock_policy import CAPITAL, DAY, SECTOR, SYMBOLS, S, _case, _menu

OLD, BANK = "申万-4801", "银行Ⅱ"


def _report(s=S, **changes):
    year = changes.get("year", 2024)
    return p.Observation(**{
        "symbol": s, "year": year, "day": date(year+1, 3, 1), "batch_id": 11,
        "sha256": "a"*64, "parent_holder_net_profit": D("110.25"),
        "prior_parent_holder_net_profit": D(100), "npl_ratio": D("1.23"),
        "prior_npl_ratio": D("1.23"), "provision_coverage_ratio": D("245.91"),
        "prior_provision_coverage_ratio": D("245.91"), **changes,
    })


def _start(name, industries, *, day=DAY, held=None):
    _, book, market = _case(day=day, holdings=held, sector=industries)
    book.setup = replace(book.setup, name=name)
    return p.Policy(name), book, market


def test_bank_contract_is_independent_and_only_bank_slots_are_matched():
    assert p.BANKS == {OLD, BANK} and p.PLAN == "20261228-1842-bank-stock-quality"
    assert p.NAMES == (
        "exit_bank_coverage", "exit_bank_profit", p.PRIMARY, p.PEER, p.EXIT,
    )
    assert (p.PRIMARY, p.PEER) in p.CONTROLS and (p.EXIT, p.PRIMARY) in p.CONTROLS
    assert p.contract()[p.PEER]["quota_before_holdings_or_budget"] is True
    assert p.contract()[p.EXIT]["require_new_fiscal_year"] is True
    assert p.Observation(**_report().evidence()) == _report()


@pytest.mark.parametrize("changes", [
    {"year": 2026}, {"symbol": "300002.SZ"}, {"day": datetime(2025, 1, 1)},
    {"day": date(2024, 12, 31)}, {"batch_id": True}, {"sha256": "A"*64},
    {"npl_ratio": D("100.01")}, {"prior_npl_ratio": D("NaN")},
    {"provision_coverage_ratio": D(-1)}, {"prior_provision_coverage_ratio": 1.2},
    {"parent_holder_net_profit": D("1.001")}, {"prior_parent_holder_net_profit": "3"},
])
def test_reject_unverified_identity_currency_and_percentage_units(changes):
    with pytest.raises(ValueError):
        _report(**changes)


@pytest.mark.parametrize("changes,level", [
    ({"parent_holder_net_profit": None}, 0), ({"prior_parent_holder_net_profit": None}, 0),
    ({"provision_coverage_ratio": None}, 0), ({"prior_provision_coverage_ratio": None}, 0),
    ({"npl_ratio": None}, 0), ({"prior_npl_ratio": None}, 0),
    ({"prior_parent_holder_net_profit": D(0)}, 1), ({"parent_holder_net_profit": D("99.99")}, 1),
    ({"npl_ratio": D("1.2301")}, 2), ({"provision_coverage_ratio": D("245.90")}, 2),
    ({"parent_holder_net_profit": D(100)}, 3), ({"npl_ratio": D("1.22")}, 3),
])
def test_level_gates_across_old_and_new_industry_labels(changes, level):
    for bank in p.BANKS:
        record = _report(**changes)
        assert record.level == level
        menu = _menu(DAY, {S: record}, sector={S: bank})
        for name, minimum in zip(p.NAMES, (1, 2, 3, 3, 3), strict=True):
            active, book, market = _start(name, {S: bank})
            decision = active.decide(book, market, menu, CAPITAL)
            assert bool(decision) == (level >= minimum)
            if decision:
                assert active.buy_signals[0]["report"]["year"] == 2024


def test_preserve_exact_cents_with_zeroes_retained_by_unit_conversion():
    amount = D("1.2345") * 10000
    item = _report(parent_holder_net_profit=amount, prior_parent_holder_net_profit=D("111.230"))
    assert item.level == 3
    assert str(item.evidence()["parent_holder_net_profit"]) == "12345.0000"
    with pytest.raises(ValueError):
        _report(parent_holder_net_profit=D("100.1230"))


def test_protect_unverified_banks_and_keep_nonbanks_in_original_order():
    a, b, c, d, e, f = SYMBOLS[:6]
    industries = {a: OLD, c: OLD, e: BANK, f: BANK}
    reports = {
        c: _report(c, npl_ratio=D("1.24")), e: _report(e), f: _report(f, day=DAY),
    }
    menu = _menu(DAY, reports, names=(a, b, c, d, e, f), sector=industries)
    assert p.bank_lists(menu) == ((e,), (c,))
    for name, ordered, ranks in (
        (p.PRIMARY, [b, d, e], [2, 4, 5]), (p.PEER, [b, c, d], [2, 3, 4]),
        (p.EXIT, [b, d, e], [2, 4, 5]),
    ):
        active, book, market = _start(name, industries)
        assert list(active.decide(book, market, menu, CAPITAL)) == ordered
        assert [x["rank"] for x in active.buy_signals] == ranks
        assert book.audit["entry_missing_report"] == 2
        assert active.buy_signals[0]["industry"] == SECTOR
        assert active.buy_signals[0]["report"] is None
    for held in (None, {c: 100}):
        active, book, market = _start(p.PEER, industries, held=held)
        market.reservation = lambda s: (D(90) if s == c else D(11), D(9))
        active.decide(book, market, menu, CAPITAL)
        assert [x["symbol"] for x in active.buy_signals] == [b, d]
        assert book.audit["entry_bank_quota"] == 1


def test_unsupported_clock_bank_identity_and_duplicate_b_names_are_rejected():
    assert p.visible(_menu(DAY, {S: _report(year=2023)}), S) is not None
    assert p.visible(_menu(date(2025, 5, 1), {S: _report(year=2023)}), S) is None
    assert p.visible(_menu(DAY, {S: _report(day=DAY)}), S) is None
    with pytest.raises(ValueError, match="mismatched"):
        p.visible(_menu(DAY, {S: _report(SYMBOLS[1])}), S)
    for names in (SYMBOLS, (S, S)):
        active, book, market = _start(p.PRIMARY, {})
        with pytest.raises(ValueError, match="top-16"):
            active.decide(book, market, _menu(DAY, {}, names=names), CAPITAL)
