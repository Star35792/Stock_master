"""Synthetic entry competition through the existing personal-rate ledger."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import pure_entry_journal as j
from tests.test_annual_peer_selection import BANK, DAY, SECTOR, B, _market
from tests.test_pure_entry_counterfactual import _panel

p, r = j.policy, j.replay
W, NOW, CONFIRM = p.PRIMARY, p.NOW, p.CONFIRM


def _sample(*, route="ordinary", later=3, miss=None, change=None, start=DAY):
    days = [start+timedelta(days=i) for i in range(61)]
    menus, ordinary, bank, *_ = _panel(days, route=route, later=later)
    sources = {"ordinary": dict(ordinary), "bank": dict(bank)}
    if miss is not None:
        day = days[miss]
        one = sources[route][day]
        sources[route][day] = replace(one, reports={})
    if change is not None:
        day, field = days[1], change
        w = menus[day].close.watch[B]
        if field == "report":
            one = sources[route][day]
            sources[route][day] = replace(one, reports={B: replace(one.reports[B], batch_id=800)})
        elif field == "industry":
            menus[day].close.watch[B] = w._replace(industry="new")
        elif field == "cash":
            menus[day].close.watch[B] = w._replace(annual_cash=(D(4),)*3)
        elif field == "quote":
            menus[day].close.watch[B] = w._replace(peer_yield=None)
        elif field == "list":
            menus[day].close.queues["value" if route == "ordinary" else "income"] = ()
    plan = r.timing._schedule(days, sources)
    augmented = r._menus(menus, sources["ordinary"], sources["bank"], plan["events"])
    batch = _market(days, BANK if route == "bank" else SECTOR)
    batch.inputs.events.clear()
    batch.inputs.quotes[B, days[4]].open = D("9.70")
    return augmented, batch


def _gap(menus, batch, industry):
    day = list(menus)[1]
    close = menus[day].close
    close.queues.update(dict.fromkeys(close, ()))
    close.watch[B] = None
    batch.inputs.quotes.pop((B, day), None)
    if industry is None:
        batch.inputs.industries[day].pop(B)
    else:
        batch.inputs.industries[day][B] = industry


def _run(
    name=W, *, action=None, rejected=None, offset=0, interval=60, extra=False, stress=False,
    stop=61, reset=0, unquoted=(), **options,
):
    menus, batch = _sample(**options)
    if unquoted:
        _gap(menus, batch, *unquoted)
    days = list(menus)
    if action is not None:
        batch.inputs.events[days[action]] = {B: ExDateEvent(D(".1"), D(), "cash_dividend")}
    if rejected is not None:
        batch.inputs.quotes[B, days[rejected]].open = D(11)
    setup = r.study.ledger.Setup(name, interval, offset, extra, stress)
    book = r.Book(setup, batch.funds, trace=True)
    original = r.base.Book(setup, batch.funds, trace=True) if name in r.CONTROL else None
    span = days[reset:stop]
    for day in span:
        candidates = r.queues(None, None, None, menus[day])
        assert tuple(candidates) == r.NAMES
        book.step(batch.day(day), candidates)
        if original:
            original.step(batch.day(day), {name: menus[day]})
            assert book.rights_prefix() == original.rights_prefix()
        elif book.active.waiting:
            assert name in (W, CONFIRM) and B in book.required()
            assert book.rights_prefix()["observing"] == [(0, B)]
    row = book.outcome(span)
    if original:
        assert row == original.outcome(span)
    return r.encoded(row), j._Period(span, menus)


@pytest.mark.parametrize("name", r.CONTROL)
def test_replay_preserves_legacy_books_and_all_rights_prefixes(name):
    _run(name)


@pytest.mark.parametrize("name", [W, CONFIRM])
def test_unranked_no_quote_but_observable_industry_ends_wait_and_binds_first_veto(name):
    row, period = _run(name, change="list", unquoted=(BANK,))
    decision, = row["journal"]["decisions"]
    stamp = str(period.days[1])
    veto = dict(source="market.industry", day=stamp, previous=SECTOR, observed=BANK)
    assert decision == [0, B, 1, "changed_industry", None, veto] and not row["trades"]
    period.witness = {(0, B): ({}, (1, BANK))}
    j._account(row, period)
    for field, value in (
        ("source", "watch"), ("day", str(DAY)), ("previous", BANK), ("observed", "unknown"),
        ("observed", "医药商业"),
    ):
        damaged = deepcopy(row)
        damaged["journal"]["decisions"][0][-1][field] = value
        with pytest.raises(ValueError, match="industry"):
            j._account(damaged, period)
    legacy, _ = _run(name, change="list", unquoted=(SECTOR,))
    with pytest.raises(ValueError, match="industry"):
        j._account(legacy, period)
    period.witness = {(0, B): ({}, None)}
    period.answers.clear()
    with pytest.raises(ValueError, match="industry"):
        j._account(row, period)


@pytest.mark.parametrize("name,day", [(W, 3), (CONFIRM, 2)])
@pytest.mark.parametrize("label", [SECTOR, None, "", "unknown", "未知"])
def test_unobserved_or_unchanged_label_never_invents_a_change(name, day, label):
    row, period = _run(name, change="list", unquoted=(label,))
    assert row["journal"]["decisions"][0][2] == day
    assert row["journal"]["decisions"][0][-1] == "selected" and row["trades"] == 1
    j._account(row, period)


@pytest.mark.parametrize("name", [W, CONFIRM])
def test_action_precedes_industry_veto_and_late_start_never_creates_old_wait(name):
    row, period = _run(name, change="list", unquoted=(BANK,), action=1)
    assert row["journal"]["decisions"] == [[0, B, 1, "action", None, "cash_dividend"]]
    j._account(row, period)
    row, period = _run(name, change="list", unquoted=(BANK,), offset=1)
    assert row["journal"]["decisions"] == []
    j._account(row, period)


@pytest.mark.parametrize("label,reason", [(BANK, "changed_industry"), (None, "trigger")])
def test_single_seat_market_veto_differs_from_price_only_upper_bound_only_when_known(label, reason):
    menus, batch = _sample(change="list")
    _gap(menus, batch, label)
    days = list(menus)
    ordinary = {d: m.ordinary for d, m in menus.items()}
    event, = r.timing._schedule(days, dict(ordinary=ordinary))["events"]
    trial = r.timing._Trial(event, ordinary[DAY], batch.funds)
    for i, day in enumerate(days):
        trial.step(batch.day(day), ordinary[day], menus[day].ranks["ordinary"], i)
    result = trial.result(days)
    assert event["upper"]["status"] == "trigger"
    assert result["decision"]["status"] == reason
    if label is None:
        assert result["decision"] == event["upper"]
    else:
        proof = dict(source="market.industry", day=str(days[1]), previous=SECTOR, observed=BANK)
        assert result["decision"]["ledger_change"] == proof
        trial.decision["ledger_change"]["observed"] = "unknown"
        with pytest.raises(ValueError):
            trial.result(days)


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("stress", [False, True])
@pytest.mark.parametrize("route", ["ordinary", "bank"])
def test_identical_arrivals_three_clocks_and_same_lot_attribution(extra, stress, route):
    results = {}
    for name, status, i in ((NOW, "immediate", 0), (W, "trigger", 3), (CONFIRM, "confirm", 1)):
        row, period = _run(name, action=10, route=route, stress=stress, extra=extra)
        assert not {"upper", "through"}.intersection(period.events[0, B].details)
        assert row["journal"]["decisions"] == [[0, B, i, status, 1, "selected"]]
        assert row["journal"]["entries"][0][1] == str(DAY+timedelta(days=i+1))
        assert row["fees"]["commission"] == "1" and D(row["stock_gross"]) == 50
        j._account(row, period)
        results[name] = period.checked[name, extra, stress, 0]
        earlier, period20 = _run(name, action=10, route=route, stress=stress, extra=extra,
                                 interval=20)
        j._account(earlier, period20)
        assert j.base._economic(earlier) == j.base._economic(row)
    pair = j._attribution([(results[W], results[NOW])])
    assert pair["unique_double_events"] == 1 and pair["double_fill_means"]["days_less"] == 3
    assert pair["double_fill_means"]["per_principal"] > 0
    assert pair["double_fill_means"]["unit_saving"] > 0
    assert pair["median_net"] == pair["contribution_to_mean_net"]["both"] > 0


@pytest.mark.parametrize("name", [W, CONFIRM])
@pytest.mark.parametrize("options,reason", [
    (dict(action=0), "action"), (dict(action=1), "action"),
    (dict(miss=1), "unavailable"), (dict(change="report"), "changed_report"),
    (dict(change="cash"), "changed_cash"), (dict(change="industry"), "changed_industry"),
    (dict(start=date(2025, 12, 31)), "year_boundary"),
])
def test_identical_waiting_termination_before_valuation_or_control_signal(name, options, reason):
    row, period = _run(name, **options)
    assert not row["trades"] and len(row["journal"]["decisions"]) == 1
    assert j._account(row, period)[1]["decisions"][reason] == 1


@pytest.mark.parametrize("change", ["list", "quote"])
def test_negative_control_requires_a_visible_valid_close_and_current_quality_membership(change):
    row, period = _run(CONFIRM, change=change)
    assert row["journal"]["decisions"][0][2:4] == [2, "confirm"]
    j._account(row, period)


@pytest.mark.parametrize("name,day", [(NOW, 1), (W, 4), (CONFIRM, 2)])
@pytest.mark.parametrize("problem", ["action", "rejected"])
def test_next_open_rejection_does_not_erase_or_repeat_trigger(name, day, problem):
    row, period = _run(name, **{problem: day})
    detail = j._account(row, period)[1]
    assert detail["buys"] == dict(signals=1, orders=1, rejected=1)
    assert not row["trades"] and row["final"] == "50000"


@pytest.mark.parametrize("kwargs", [dict(offset=1), dict(reset=1), dict(offset=3, reset=10)])
def test_reset_and_late_account_do_not_recycle_an_already_seen_arrival(kwargs):
    for name in p.NAMES:
        row, period = _run(name, **kwargs)
        j._account(row, period)
        assert not row["journal"]["decisions"] and not row["trades"]


def test_window_end_still_waiting_pending_fill_and_twentieth_close_no_rollover():
    row, period = _run(stop=3)
    j._account(row, period)
    assert row["journal"]["observing"] == [[0, B]]
    row, period = _run(stop=4)
    assert j._account(row, period)[1]["buys"]["pending"] == row["pending"] == 1
    row, period = _run(later=20)
    assert row["journal"]["decisions"][0][2:4] == [20, "trigger"]
    j._account(row, period)
    row, period = _run(later=21)
    assert j._account(row, period)[1]["decisions"]["expired"] == 1


def test_lot_cash_industry_and_seat_limits_explain_real_denials_without_reserving_a_watch():
    orders = p.orders
    names = [f"60000{i}.SH" for i in range(10)]
    labels = {s: "bank" if i < 4 else str(i) for i, s in enumerate(names)}
    picks = [orders.rank.Pick(s, labels[s], None, "income") for s in names]
    market = Row(
        industry=labels.get, reservation=lambda s: (D(11), D(9)), day=DAY,
    )
    book = Row(
        setup=Row(stress=False), holdings={}, prices={}, cash=D(50000), tariffs=orders.HUAXIN,
    )
    targets, why = p._allocate(book, market, book.cash, picks)
    assert len(targets) == 8 and why[names[-1]] == "full"
    book.holdings, book.prices = {names[0]: 2000}, {names[0]: D(10)}
    _, why = p._allocate(book, market, book.cash, picks)
    assert why[names[0]] == "held" and why[names[1]] == "industry"
    book.cash = D(0)
    assert p._allocate(book, market, D(50000), picks)[1][names[4]] == "cash"
    book.cash, market.reservation = D(50000), lambda s: (D(100), D(90))
    assert p._allocate(book, market, D(50000), picks)[1][names[4]] == "lot"


@pytest.mark.parametrize("damage", ["status", "earlier", "drop", "fill", "rank", "inventory"])
def test_entry_journal_rejects_changed_order_trigger_or_attribution(damage):
    row, period = _run()
    journal = row["journal"]
    if damage == "status":
        journal["decisions"][0][3] = "confirm"
    if damage == "earlier":
        journal["decisions"][0][2] -= 1
    if damage == "drop":
        journal["decisions"].clear()
    if damage == "fill":
        journal["entries"][0][-1] = "7"
    if damage == "rank":
        journal["buy_signals"][0]["candidate_rank"] = 3
    if damage == "inventory":
        journal["inventory"][B][2] = "3"
    with pytest.raises(ValueError):
        j._account(row, period)


def test_reset_gate_uses_all_four_layers_and_both_controls_with_no_missing_period_imputation():
    windows = [dict(joint=dict(
        sufficient=True, by_case={
            key: {name: dict(median_net=D(1)) for name in (NOW, CONFIRM)} for key in j.CASES
        },
    )) for _ in range(6)]
    assert j._resets(windows)["passed"]
    bad = deepcopy(windows)
    bad[2]["joint"]["by_case"]["strict_stress"][CONFIRM]["median_net"] = D(-4)
    assert not j._resets(bad)["passed"]
    windows[1]["joint"]["sufficient"] = False
    assert j._resets(windows) == dict(status="insufficient", insufficient=[2], passed=False)
