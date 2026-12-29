"""Synthetic issuer reports, frozen candidate order and the existing personal-fee book."""

import json
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    disclosed_stock_policy as p,
    mixed_cash_account as ledger,
    replay_pure_stock as replay,
)
from tests.test_mixed_cash_account import DAYS, S, environment

DAY, CAPITAL = DAYS[0], D(50000)
SECTOR, OTHER = "食品加工", "医药商业"
SYMBOLS = [f"600{i:03d}.SH" for i in range(17)]
STAGES = (
    "industry", "coverage", "profit", "cash", "deterioration", "three_coverage", "sustained",
)


def _prior(year, *, profit="100", cash="100"):
    return {
        year-i: {p.PARENT: D(profit), p.CASH: D(cash), "revenue": D(999)}
        for i in (1, 2)
    }


def _report(symbol=S, **overrides):
    year = overrides.get("year", 2024)
    return p.Observation(**{
        "symbol": symbol, "year": year, "day": date(year+1, 3, 15),
        "batch_id": 101, "sha256": "a"*64, "revenue": D(300),
        p.PARENT: D(100), "adjusted_parent_profit": D(85), p.CASH: D(100),
        "prior": _prior(year), **overrides,
    })


def _menu(day, reports, *, names=(S,), sector=None):
    sector = sector or {}
    return Row(
        day=day, reports=reports, close={
            queue: tuple(p.orders.rank.Pick(s, sector.get(s, SECTOR), None, queue) for s in names)
            for queue in ("income", "value")
        },
    )


def _case(
    name=p.PRIMARY, *, day=DAY, offset=0, age=0, holdings=None, sector=None, stress=False,
):
    owned = holdings or {}
    book = Row(
        setup=ledger.Setup(name, 60, offset, False, stress),
        days=[day-timedelta(days=i) for i in range(age, -1, -1)],
        holdings=owned, prices=dict.fromkeys(owned, D(10)),
        cash=CAPITAL, tariffs=p.orders.HUAXIN, audit=Counter(), pending=(), fills=[], log=[],
    )
    market = Row(
        day=day, industry=lambda s: (sector or {}).get(s, SECTOR),
        reservation=lambda s: (D(11), D(9)),
    )
    return p.Policy(name), book, market


def test_contract_and_predeclared_incremental_comparisons_are_canonical():
    assert p.NAMES[:-1] == tuple(f"exit_{r}_{stage}" for r in ("b", "v") for stage in STAGES)
    assert p.NAMES[-1] == p.SAME_INDUSTRY == "exit_v_same_industry"
    assert p.PRIMARY == "exit_v_cash" and p.PLAN == "20261228-1723-pure-stock-disclosures"
    assert len(set(p.controls())) == len(p.CONTROLS) == 17
    assert p.CONTROLS[-1] == (p.PRIMARY, p.SAME_INDUSTRY)
    assert p.contract()[p.SAME_INDUSTRY]["plan"] == "20261228-1828-pure-stock-industry-control"
    assert (p.PRIMARY, "exit_v_coverage") in p.CONTROLS
    assert ("exit_b_industry", "exit_daily") in p.CONTROLS
    assert ("exit_v_industry", "exit_value_hold") in p.CONTROLS
    assert [b for a, b in p.CONTROLS if a == "exit_b_sustained"] == ["exit_b_three_coverage"]
    assert p.contract() == json.loads(json.dumps(p.contract()))
    for name, rule in p.contract().items():
        assert rule["research_only"] and rule["ex_post"] and not rule["pit_verified"]
        assert rule["queue"] == ("income" if name.startswith("exit_b_") else "value")
        assert rule["daily"] and len(rule["ordinary_sha256"]) == 64


def test_equal_industry_control_matches_counts_before_accounts_and_uses_original_value_ranks():
    a, b, c, d, e, f, g, h, k = SYMBOLS[:9]
    sector = {b: OTHER, c: OTHER, e: "银行", k: OTHER}
    reports = {s: _report(s) for s in (d, e, f, k)}
    reports.update({
        a: _report(a, act_cash_flow_net=D("-1")), b: _report(b, act_cash_flow_net=D(10)),
        c: _report(c, adjusted_parent_profit=D(-20)), g: _report(g, day=DAY),
    })
    menu = _menu(DAY, reports, names=(h, a, b, c, d, e, f, g, k), sector=sector)
    assert p.peer_lists(menu) == ((d, f, k), (a, b, d))
    for name, keep, ranks in ((p.PRIMARY, [d, f, k], [5, 7, 9]),
                              (p.SAME_INDUSTRY, [a, b, d], [2, 3, 5])):
        policy, book, market = _case(name, sector=sector)
        plan = policy.decide(book, market, menu, CAPITAL)
        assert list(plan) == keep
        assert [event["rank"] for event in policy.buy_signals] == ranks
        assert book.audit["entry_missing_report"] == 2
        assert book.audit["entry_not_ordinary"] == book.audit["entry_not_profitable"] == 1
        assert book.audit["entry_industry_quota" if name == p.SAME_INDUSTRY
                          else "entry_cash_shortfall"] == 2


@pytest.mark.parametrize("held", [False, True])
def test_selected_but_already_held_or_unaffordable_cannot_be_replaced_in_a_quota(held):
    a, b = SYMBOLS[:2]
    items = {a: _report(a, act_cash_flow_net=D(0)), b: _report(b)}
    menu = _menu(DAY, items, names=(a, b))
    assert p.peer_lists(menu) == ((b,), (a,))
    policy, book, market = _case(p.SAME_INDUSTRY, holdings={a: 100} if held else {})
    market.reservation = lambda s: (D(100) if s == a else D(11), D(9))
    assert policy.decide(book, market, menu, CAPITAL) is None
    assert book.audit["entry_industry_quota"] == 1 and not policy.buy_signals


def test_peer_control_has_no_aggregate_cross_industry_slots_or_duplicate_names():
    a, b = SYMBOLS[:2]
    reports = {a: _report(a, act_cash_flow_net=D(0)), b: _report(b)}
    menu = _menu(DAY, reports, names=(a, b), sector={b: OTHER})
    assert p.peer_lists(menu) == ((b,), (b,))
    menu.reports[b] = _report(b, parent_holder_net_profit=D(0))
    assert p.peer_lists(menu) == ((), ())
    with pytest.raises(ValueError, match="unique"):
        p.peer_lists(_menu(DAY, reports, names=(a, a)))


@pytest.mark.parametrize("updates", [
    {"symbol": "600000.SZ"}, {"symbol": "300001.SZ"}, {"year": True},
    {"day": date(2024, 12, 31)}, {"day": datetime(2025, 1, 1)},
    {"batch_id": 0}, {"batch_id": True}, {"sha256": "unsigned"},
    {"revenue": 1.1}, {p.CASH: D("NaN")}, {p.PARENT: D("0.001")},
    {"prior": {"2023": {}}}, {"prior": {2024: {}}}, {"prior": {2023: {p.CASH: 1}}},
])
def test_invalid_document_identity_and_amounts_fail_before_any_decision(updates):
    with pytest.raises(ValueError):
        _report(**updates)


def test_comparisons_stay_with_the_original_report_and_use_full_decimal_precision():
    prior = _prior(2024, profit="100000.01", cash="100000")
    with localcontext(prec=4):
        item = _report(prior=prior, act_cash_flow_net=D("100.01"))
        rich = replace(item, act_cash_flow_net=D("100.02"))
    assert item.level == 4 and rich.level == 5
    prior[2023][p.PARENT] = D(0)
    assert item.prior[2023][p.PARENT] == D("100000.01")
    assert "revenue" not in item.prior[2023]
    with pytest.raises(TypeError):
        item.prior[2023][p.CASH] = D(0)
    proof = item.evidence()
    proof["prior"].clear()
    assert len(item.prior) == 2
    assert p.Observation(**item.evidence()) == item


@pytest.mark.parametrize("route", ["b", "v"])
@pytest.mark.parametrize("updates,allowed", [
    (None, 1), ({"adjusted_parent_profit": None}, 1), ({"revenue": None}, 1),
    ({p.CASH: None}, 1), ({p.PARENT: None}, 1), ({"revenue": D(0)}, 2),
    ({p.PARENT: D(-1)}, 2), ({"adjusted_parent_profit": D(0)}, 2),
    ({p.CASH: D("99.99")}, 3), ({"prior": {}}, 5), ({"prior": {2023: {}}}, 5),
    ({"prior": _prior(2024, profit="0")}, 6), ({"prior": _prior(2024, cash="99")}, 6),
    ({}, 7),
])
def test_isolated_entry_conditions_for_both_routes(route, updates, allowed):
    records = {} if updates is None else {S: _report(**updates)}
    menu = _menu(DAY, records)
    for i, stage in enumerate(STAGES):
        policy, book, market = _case(f"exit_{route}_{stage}")
        order = policy.decide(book, market, menu, CAPITAL)
        assert bool(order) == (i < allowed)
        if order:
            assert list(order) == [S] and order[S].shares == 500
            event, = policy.buy_signals
            assert event["entry"] == stage and event["industry"] == SECTOR
            assert event["signal"] == DAY and event["rank"] == 1
            assert (event["report"] is None) == (stage == "industry")
            if event["report"]:
                assert event["report"]["batch_id"] == 101
                assert event["report"]["sha256"] == "a"*64


@pytest.mark.parametrize("decision,year,published,buy", [
    (date(2025, 1, 3), 2023, date(2024, 3, 10), True),
    (date(2025, 4, 30), 2023, date(2024, 3, 10), True),
    (date(2025, 5, 1), 2023, date(2024, 3, 10), False),
    (date(2025, 3, 12), 2024, date(2025, 3, 12), False),
    (date(2025, 3, 12), 2024, date(2025, 3, 13), False),
    (date(2025, 3, 13), 2024, date(2025, 3, 12), True),
    (date(2025, 6, 2), 2024, date(2025, 3, 12), True),
    (date(2025, 1, 1), 2022, date(2023, 4, 23), False),
])
def test_no_same_day_or_stale_original_and_no_filling_from_future_disclosures(
    decision, year, published, buy,
):
    policy, book, market = _case(day=decision)
    menu = _menu(decision, {S: _report(year=year, day=published)})
    assert bool(policy.decide(book, market, menu, CAPITAL)) is buy


def test_excludes_unknown_and_financial_labels_preserves_rank_and_cash():
    a, b, c, d, e = SYMBOLS[:5]
    sector = {a: "银行", b: "unknown", d: OTHER}
    policy, book, market = _case(sector=sector)
    book.cash = D(6000)
    reports = {s: _report(s) for s in (a, b, d, e)}
    menu = _menu(DAY, reports, names=(a, b, c, d, e), sector=sector)
    menu.close["income"] = ()
    plan = policy.decide(book, market, menu, CAPITAL)
    assert list(plan) == [d] and plan[d].shares == 500
    assert policy.buy_signals[0]["rank"] == 4
    assert book.audit["entry_not_ordinary"] == 2 and book.audit["entry_missing_report"] == 1
    assert policy.prefix()["pending_reports"][d] == reports[d].evidence()
    assert policy.prefix()["held_reports"] == {}


def test_only_original_top_16_and_account_terms_are_admissible():
    policy, book, market = _case()
    with pytest.raises(ValueError, match="top-16"):
        policy.decide(book, market, _menu(DAY, {}, names=SYMBOLS), CAPITAL)
    with pytest.raises(ValueError, match="mismatched"):
        policy.decide(book, market, _menu(DAY, {S: _report(SYMBOLS[1])}), CAPITAL)
    with pytest.raises(ValueError, match="candidate"):
        policy.decide(book, market, _menu(DAY, {}, sector={S: OTHER}), CAPITAL)
    book.tariffs = p.orders.TARIFFS
    with pytest.raises(ValueError, match="fee basis"):
        policy.decide(book, market, _menu(DAY, {}), CAPITAL)


@pytest.mark.parametrize("updates,causes", [
    ({p.PARENT: D(0)}, ["nonpositive_parent"]),
    ({"adjusted_parent_profit": D("-0.01")}, ["nonpositive_adjusted"]),
    ({p.CASH: D("-0.01")}, ["negative_operating_cash"]),
    ({p.CASH: D(-1), "adjusted_parent_profit": D(0), p.PARENT: D(-1)},
     ["nonpositive_parent", "nonpositive_adjusted", "negative_operating_cash"]),
    ({p.CASH: D(0)}, []), ({p.CASH: D(1)}, []), ({"revenue": D(-1)}, []),
    ({p.CASH: None, p.PARENT: D(-1)}, []), ({"revenue": None, p.CASH: D(-1)}, []),
    ({"day": DAY, p.CASH: D(-1)}, []),
])
def test_exit_needs_a_verified_current_event_not_merely_a_failed_entry_gate(updates, causes):
    for name in p.NAMES:
        policy, book, market = _case(name, age=13, holdings={S: 500})
        # Held but absent from both queues. Prior comparison fields are not required for exit.
        item = _report(prior={}, **updates)
        plan = policy.decide(book, market, _menu(DAY, {S: item}, names=()), CAPITAL)
        sells = name.endswith(("deterioration", "three_coverage", "sustained"))
        if sells and causes:
            assert plan == {} and policy.live[S]["evidence"]["causes"] == causes
            assert policy.live[S]["evidence"]["report"] == item.evidence()
            assert book.audit["off_cycle_exits"] == 1
        else:
            assert plan is None and not policy.live


def test_newly_published_correction_can_exit_but_no_stale_version_replaces_a_newer_one():
    policy, book, market = _case("exit_b_deterioration", holdings={S: 300})
    first = _report()
    old = _report(year=2023, act_cash_flow_net=D(-1))
    corrected = _report(day=DAY, act_cash_flow_net=D(-1), batch_id=102, sha256="b"*64)
    for i, item in enumerate((first, None, old, first, corrected)):
        market.day = DAYS[i]
        book.days = DAYS[:i+1]
        reports = {S: item} if item else {}
        result = policy.decide(book, market, _menu(DAYS[i], reports, names=()), CAPITAL)
        if i < 4:
            assert result is None and not policy.live
        else:
            assert result == {}
    assert policy.live[S]["signal"] == DAYS[4]
    assert policy.live[S]["evidence"]["report"]["batch_id"] == 102
    assert book.audit["review_older_report"] == 1
    assert book.audit["review_new_report"] == 2


def test_no_sale_on_sector_loss_or_unsupported_same_day_change():
    policy, book, market = _case("exit_v_sustained", holdings={S: 100})
    menu = _menu(DAY, {S: _report()}, names=())
    assert policy.decide(book, market, menu, CAPITAL) is None
    menu.reports[S] = _report(adjusted_parent_profit=D(-1), sha256="b"*64)
    with pytest.raises(ValueError, match="ambiguous disclosure"):
        policy.decide(book, market, menu, CAPITAL)
    market.industry = lambda s: "unknown"
    assert policy.decide(book, market, menu, CAPITAL) is None
    assert not policy.live and book.audit["review_industry_unavailable"] == 1


def test_no_sale_financing_an_entry_and_no_rebalance_of_remaining_seats():
    held = {s: 100 for s in SYMBOLS[:8]}
    policy, book, market = _case("exit_b_deterioration", holdings=held)
    reports = {s: _report(s) for s in SYMBOLS[:9]}
    reports[S] = _report(act_cash_flow_net=D(-1))
    plan = policy.decide(book, market, _menu(DAY, reports, names=SYMBOLS[:9]), CAPITAL)
    assert list(plan) == SYMBOLS[1:8]
    assert all(t.shares == 100 for t in plan.values())
    assert not policy.buy_signals and len(policy.live) == 1


def _run(*, stress=False, supplemental=False, name="exit_v_deterioration", offset=0,
         end=24, reject_buy=False):
    batch = environment()
    for day in DAYS:
        batch.inputs.industries[day][S] = SECTOR
    if reject_buy:
        batch.inputs.quotes[S, DAYS[1]].open = D(11)
    batch.inputs.quotes[S, DAYS[7]].open = D(9)
    setup = ledger.Setup(name, 60, offset, supplemental, stress)
    book = replay.Book(setup, batch.funds, trace=True)
    book.active = p.Policy(name)
    original = _report(year=2023)
    revised = _report(day=DAYS[5], batch_id=102, sha256="b"*64, act_cash_flow_net=D(-2))
    for i, day in enumerate(DAYS[:end]):
        # One new adverse report while held. It leaves the panel the very next day.
        reports = {S: original} if i <= 5 else ({S: revised} if i == 6 else {})
        menu = _menu(day, reports, names=(S,) if i < 3 else ())
        book.step(batch.day(day), {name: menu})
    return book, book.outcome(DAYS[:end])


@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("supplemental", [False, True])
def test_shared_book_limits_redelivery_costs_and_tax_reconcile(stress, supplemental):
    book, result = _run(stress=stress, supplemental=supplemental, reject_buy=True)
    assert result["trades"] == 2 and not book.holdings
    assert result["stock_gross"] == 50 and result["tax"] == 10
    assert result["fees"]["commission"] == 2
    assert result["fees"]["stamp_duty"] == D("2.50")
    assert result["fees"]["impact"] == D(50 if stress else 15)
    assert result["final"] == CAPITAL+50-10-result["friction"]
    journal = result["journal"]
    first, retry = journal["buy_signals"]
    assert first["status"] == "rejected" and first["result"] == "limit_up"
    assert retry["status"] == "filled" and retry["signal"] == DAYS[1]
    assert retry["execution_day"] == DAYS[2] and retry["report"]["year"] == 2023
    assert journal["entries"] == [(DAYS[1], DAYS[2], S, 500, D(10))]
    event, = journal["exits"]
    assert event["signal"] == DAYS[6] and event["reason"] == "deterioration"
    assert event["evidence"]["report"]["batch_id"] == 102
    assert event["orders"][0][3:] == [DAYS[7], "limit_down"]
    assert event["orders"][1][0] == DAYS[7] and event["filled"] == (DAYS[8], D(10))
    assert result["audit"]["exit_rejects"] == 1 and result["audit"]["buy_rejects"] == 1
    assert not book.active.live and book.active.prefix()["held_reports"] == {}


def test_offset_and_pending_disclosure_orders_are_distinct_from_fills():
    _, cash = _run(name=p.PRIMARY, offset=3)
    assert not cash["trades"] and not cash["journal"]["buy_signals"]
    book, result = _run(end=8)
    assert result["pending"] == 1 and result["trades"] == 1
    assert result["audit"]["exit_unresolved"] == 1 and S in book.active.live
    assert result["journal"]["exits"][0]["filled"] is None
    assert book.active.prefix()["held_reports"][S]["batch_id"] == 102
    _, held = _run(name=p.PRIMARY)
    assert not held["journal"]["exits"] and held["trades"] == 1


def test_unfunded_and_pending_purchase_keep_their_original_evidence():
    for freeze in (False, True):
        policy, book, market = _case()
        policy.decide(book, market, _menu(DAY, {S: _report()}), CAPITAL)
        if freeze:
            book.pending = (p.orders.Order(DAY, S, 500, D(11), D(5510), False),)
        policy.frozen(book, market)
        event, = policy.finish(book)["buy_signals"]
        assert event["status"] == ("pending" if freeze else "deferred")
        assert event["report"]["batch_id"] == 101
        assert not policy.entries
