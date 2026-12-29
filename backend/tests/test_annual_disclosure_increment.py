"""Hand-made notices, statements and panels. No local history or service access."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace as Row

import pytest

from app.data_sources.bank_annual_text import BankReport
from scripts.research import annual_disclosure_increment as a
from tests.test_replay_disclosed_stock import _menus, _rules

f, peers = a.filings, a.peers
FIRST, LAST = date(2021, 1, 18), date(2026, 12, 25)
NOT_RECORDED = date(2026, 12, 29)
NAMES = tuple(f"60000{i}.SH" for i in range(10))
A, B, C = NAMES[:3]
DAY = date(2021, 4, 10)
CASH = "act_cash_flow_net"


def _market(names, years, *, bank=False, day=DAY, value=D(100)):
    directory, records = {}, {}
    for i, symbol in enumerate(names):
        for y in years:
            published = day.replace(year=y+1)
            key = (symbol, y)
            batch = 10000*i+y
            directory[key] = f.issuer.Index(
                symbol, y, published, None, "matched", str(batch), batch, (),
            )
            slope = 1 if i < 5 else -1
            profit = value+slope*(y-2019)
            if bank:
                report = BankReport(
                    symbol, y, D("1.25"), D("1.25"), D("170"), D("170"), {}, "group",
                    profit, profit-slope,
                )
            else:
                report = f.source.Report(
                    symbol, y, D(200), profit, D(150), {},
                    {y-1: {a.PARENT: profit-slope, CASH: D(150)}}, adjusted_parent_profit=D(90),
                )
            records[key] = f.Original(
                report, batch, f"{batch:064x}", published, NOT_RECORDED, "dated",
            )
    proof = dict(
        version=f.BANK_VERSION if bank else f.VERSION,
        directory=dict(selection=f.issuer.signature(directory)), issues={},
        scope_sha256=f.store.digest(sorted(directory)), values_sha256=f._value_digest(records),
        receipts_sha256="2"*64, earliest_receipt=str(NOT_RECORDED), stock_years=len(directory),
        research_only=True, pit_verified=False, automatic_promotion=False, ex_post=True,
    )
    if not bank:
        proof["screen"] = dict(peers.annual.notices.SCREEN_BINDING)
    return f.Market(directory, records, NOT_RECORDED, proof)


def _fixture(monkeypatch, names=NAMES):
    days = [FIRST+timedelta(days=i) for i in range(1439)]+[LAST]
    menus = _menus(days, names)
    for year in range(2021, 2025):
        day = DAY.replace(year=year)
        for delta, amount in ((-1, ".01"), (0, ".9"), (60, "-.4"), (61, ".03")):
            d = day+timedelta(days=delta)
            for i, s in enumerate(names):
                menus[d].close.trends[s] = D(0), D(amount) if i < 5 else D(0)
    original = _rules(menus)
    proof = dict(funds="f"*64)
    h = Row(
        days=days, funds=Row(sha256=proof["funds"]), proof=proof, verify_derived=lambda: None,
        tape=dict.fromkeys(days, ((), dict.fromkeys(peers.study.ranks.STOCKS, ()))),
    )
    monkeypatch.setattr(peers.base.report.panel, "INPUT_SHA", a.digest(proof))
    monkeypatch.setattr(peers.base, "PANEL", a.digest(original["panel"]))
    markets = _market(names, range(2019, 2024)), _market((), (), bank=True)
    rules = []
    for market, (adapter, replay, _, _) in zip(markets, a.ROUTES.values(), strict=True):
        _, local = adapter.project(menus, market)
        reports, reconstructed = adapter.project(menus, market, strict=False)
        _, info = replay.prepare(menus, reports)
        provenance = dict(
            market.proof, shortlist_scope_sha256=adapter.SCOPE, local_clock=local,
            timing="close_after_announcement", reconstructed=reconstructed,
        )
        rules.append(replay.rules(original, info, provenance))
    return h, menus, *markets, *rules


def _forbidden(*args, **kwargs):
    pytest.fail("unexpected I/O or premature return analysis")


def test_both_stages_rebuild_both_clocks_and_no_early_price_response(monkeypatch):
    args = _fixture(monkeypatch)
    monkeypatch.setattr(f, "load", _forbidden)
    monkeypatch.setattr(f.store, "control", _forbidden)
    monkeypatch.setattr(a.banks, "labels", _forbidden)
    monkeypatch.setattr(a.ordinary, "prepare", _forbidden)
    monkeypatch.setattr(a.banks, "prepare", _forbidden)
    with monkeypatch.context() as patch:
        patch.setattr(a, "_estimate", _forbidden)
        first = a.coverage(*args)
    assert first["status"] == "coverage_only" and "estimates" not in first
    assert first["gate"]["counts"] == dict(years=4, events=40, symbols=10, up=20, down=20)
    assert not first["gate"]["finite_95_possible"]
    result = a.diagnose(*args)
    assert json.loads(json.dumps(result)) == result and not result["executable_pnl"]
    assert result["events_sha256"] == a.digest(first["events"])
    assert result["estimates_sha256"] == a.digest(result["estimates"])
    assert result["sources"]["clocks"]["ordinary"]["local_documents"] == 0
    row = next(e for e in result["events"] if e["included"])
    assert row["prior_close"] == "2021-04-09" and row["signal"] == "2021-04-11"
    assert row["old_local"] == row["new_local"] == "not_verified_locally"
    assert row["old"]["fiscal_year"] == row["new"]["fiscal_year"]-1 == 2019
    assert row["controls"] == list(NAMES[1:])
    est = result["estimates"]
    assert result["status"] == "not_confirmed" and not est["further_study_only"]
    assert est["failed"] == ["post_insufficient_years", "increment_insufficient_years"]
    assert est["summary"]["post"]["interval_95"] is None
    assert D(est["summary"]["post"]["conditional_coverage"]) == D(".875")
    assert D(est["summary"]["pre"]["median"]) == D(".02")
    assert D(est["summary"]["post"]["median"]) == D(".06")
    assert D(est["summary"]["increment"]["median"]) == D(".04")
    assert len(est["leave_one_out"]["symbol"]) == 10
    assert len(est["leave_one_out"]["year"]) == 4


def test_insufficient_pairs_do_not_emit_returns_and_changed_sources_fail_closed(monkeypatch):
    args = _fixture(monkeypatch, (A, B))
    monkeypatch.setattr(a, "_estimate", _forbidden)
    result = a.diagnose(*args)
    assert result["status"] == "insufficient_coverage" and "estimates" not in result
    assert result["gate"]["failed"] == list(a.MINIMUM)
    assert all(not e["included"] for e in result["events"])
    bad = deepcopy(args[-2])
    bad["filing_provenance"]["local_clock"]["documents"] += 1
    with pytest.raises(ValueError, match="strict"):
        a.diagnose(*args[:-2], bad, args[-1])
    bad = deepcopy(args[-2])
    bad["filing_provenance"]["receipts_sha256"] = "3"*64
    with pytest.raises(ValueError, match="different original"):
        a.coverage(*args[:-2], bad, args[-1])
    args[1][FIRST].close.trends[A] = D(0), D(0)
    with pytest.raises(ValueError, match="market"):
        a.coverage(*args)


def _changed(market, y, **updates):
    origin = market.originals[A, y]
    market.originals[A, y] = replace(origin, report=replace(origin.report, **updates))


def _event(*, bank=False, weekend=False, tail=61):
    first = DAY-timedelta(days=62)
    days = [first+timedelta(days=i) for i in range(63+tail)]
    if weekend:
        days.remove(DAY)
    menus = _menus(days, (A, B, C))
    if bank:
        for menu in menus.values():
            for s, watch in menu.close.watch.items():
                menu.close.watch[s] = watch._replace(industry="银行Ⅱ")
    market = _market((A,), (2019, 2020), bank=bank)
    row = dict(route="bank" if bank else "ordinary", symbol=A, published=DAY, fiscal_year=2020)
    return row, days, menus, market, dict.fromkeys((A, B, C), first), {}


@pytest.mark.parametrize("bank", [True, False])
def test_exact_comparables_even_one_unit_or_percentage_tick_is_material(bank):
    args = _event(bank=bank)
    row, days, _, market, *_ = args
    if bank:
        _changed(market, 2020, prior_provision_coverage=D("170.01"))
        field = "provision_coverage"
    else:
        _changed(market, 2020, prior={2019: {a.PARENT: D(100), CASH: D("150.01")}})
        field = CASH
    assert a._qualify(*args) == "different_comparable"
    assert row["differences"] == [field]
    assert row["comparative_minus_previous"][field] == D(".01")
    assert row["previous"][field] == row["current"][field]
    assert "side" not in row and days[-1] == row["through"]


def test_bank_group_prior_level_uses_only_current_columns_of_older_original():
    args = _event(bank=True, weekend=True)
    row, _, _, market, *_ = args
    _changed(market, 2019, prior_parent_holder_net_profit=None)
    assert a._qualify(*args) == "complete" and row["side"] == "up"
    assert row["prior_close"] == DAY-timedelta(days=1)
    assert row["signal"] == DAY+timedelta(days=1)
    _changed(market, 2020, prior_npl_ratio=None)
    assert a._qualify(*args) == "missing_comparable"
    _changed(market, 2020, basis="parent")
    with pytest.raises(ValueError, match="bank basis"):
        a._qualify(*args)


@pytest.mark.parametrize("case", [
    "not_tracked_before_notice", "new_no_verified_original", "old_outside_scope",
    "old_superseded", "new_superseded", "missing_current", "missing_comparable", "flat",
    "right_censored", "outside_pool_or_changed_industry", "no_control", "overlap",
    "repeat_company_year", "incomplete_after", "incomplete_before", "old_late_or_invalid_year",
])
def test_coverage_breaks_are_explicit_no_lookahead_or_replacement(case):
    args = _event(tail=60 if case == "right_censored" else 61)
    row, days, menus, market, first, reserved = args
    p, t = DAY-timedelta(days=1), DAY+timedelta(days=1)
    if case == "not_tracked_before_notice":
        first[A] = DAY
    elif case == "new_no_verified_original":
        del market.originals[A, 2020]
    elif case == "old_outside_scope":
        del market.directory[A, 2019]
    elif case.endswith("superseded"):
        k = (A, 2019 if case.startswith("old") else 2020)
        market.directory[k] = replace(market.directory[k], invalidated=DAY)
    elif case == "old_late_or_invalid_year":
        k = A, 2019
        late = date(2020, 5, 1)
        market.directory[k] = replace(market.directory[k], day=late)
        market.originals[k] = replace(market.originals[k], day=late)
    elif case == "missing_current":
        _changed(market, 2019, adjusted_parent_profit=None)
    elif case == "missing_comparable":
        _changed(market, 2020, prior={2018: {a.PARENT: D(100), CASH: D(150)}})
    elif case == "flat":
        _changed(market, 2020, parent_holder_net_profit=D(100))
    elif case == "outside_pool_or_changed_industry":
        menus[t].close.watch[A] = menus[t].close.watch[A]._replace(liq_rank=None)
    elif case == "no_control":
        first[C] = DAY
        menus[p].close.watch[B] = None
    elif case == "overlap":
        reserved[A] = 2020, p-timedelta(days=60)
    elif case == "repeat_company_year":
        reserved[A] = t.year, p-timedelta(days=61)
    elif case.startswith("incomplete"):
        menus[p if case.endswith("before") else days[-1]].close.trends[C] = D(1), None
    assert a._qualify(*args) == case
    if case.startswith("incomplete"):
        assert row["controls"] == [B, C] and row["missing"] == [C]
        assert reserved[A] == (t.year, days[-1])


def test_loss_reduction_is_up_and_further_revision_cannot_backdate():
    args = _event()
    row, _, _, market, *_ = args
    _changed(market, 2019, parent_holder_net_profit=D(-2))
    _changed(market, 2020, parent_holder_net_profit=D(-1),
             prior={2019: {a.PARENT: D(-2), CASH: D(150)}})
    market.directory[A, 2019] = replace(market.directory[A, 2019], invalidated=DAY+timedelta(1))
    assert a._qualify(*args) == "complete"
    assert row["side"] == "up" and row["previous_loss"] and row["current_loss"]


def test_exact_signed_year_interval_and_preexisting_spread_falsification(monkeypatch):
    assert a._interval([F(1)]*5)["interval_95"] is None
    info = a._interval([F(1)]*6)
    assert info["sign_p_two_sided"] == F(1, 32)
    assert info["interval_95"] == [1, 1] and info["conditional_coverage"] == F(31, 32)
    assert a._interval([F(0)]*6)["sign_p_two_sided"] is None
    assert a._interval([F(0), F(1), F(-1)])["sign_p_two_sided"] == 1
    rows = [
        dict(
            symbol=s, year=y, side="up" if i < 5 else "down", status="complete",
            pre=dict(relative=F(1) if i < 5 else F(0)),
            post=dict(relative=F(2) if i < 5 else F(0)),
        )
        for y in range(2021, 2027) for i, s in enumerate(NAMES)
    ]
    assert a._gate(rows)["passed"]
    monkeypatch.setattr(a, "_one", lambda m, e, i: m)
    assert a._estimate({}, rows)["further_study_only"]
    for r in rows:
        r["pre"] = r["post"]
    audit = a._estimate({}, rows)
    assert "increment_lower_bound" in audit["failed"] and not audit["further_study_only"]
    assert audit["summary"]["post"]["median"] > 0
    for r in rows:
        r["pre"] = dict(relative=F(0))
        r["post"] = dict(relative=F(r["symbol"] == A))
    audit = a._estimate({}, rows)
    assert "post_leave_one_symbol" in audit["failed"]
    assert audit["leave_one_out"]["symbol"][A]["post"] == 0
