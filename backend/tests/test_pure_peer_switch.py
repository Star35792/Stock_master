"""Synthetic eight-stock household. No external data or broker interface."""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    pure_peer_journal as audit,
    pure_peer_staggered as staggered,
    replay_pure_peer as r,
)
from tests.test_annual_peer_selection import _market
from tests.test_pure_stock_positions import SYMBOLS

p = r.policy
OLD, NEW, BACKUP = SYMBOLS[0], SYMBOLS[8], SYMBOLS[9]
DAYS = [date(2025, 2, 3)+timedelta(days=i) for i in range(61)]


class _Close(dict):
    pass


def _sample(problem=None):
    batch = _market(DAYS)
    bar = next(iter(batch.inputs.quotes.values()))
    batch.inputs.events.clear()
    labels = {s: f"industry{i//2}" for i, s in enumerate(SYMBOLS)}
    labels[SYMBOLS[1]] = "industry_solo"
    labels[NEW] = labels[BACKUP] = labels[OLD]
    menus = {}
    for i, day in enumerate(DAYS):
        industries = batch.inputs.industries[day] = dict(labels)
        if problem == "industry" and i == 1:
            industries[OLD] = "other"
        if problem == "changed" and i == 22:
            industries[NEW] = "other"
        for s in SYMBOLS:
            k = s, day
            batch.inputs.quotes[k] = Row(**dict(vars(bar), symbol=s, trade_date=day))
            batch.policy.status[k] = "normal"
            batch.policy.bands[k] = ("inferred_pre_close", D(11), D(9))
        names = SYMBOLS[:8] if i == 0 else (NEW,)
        if i in (1, 21) and problem == "still_in":
            names = OLD, NEW
        if i == 1 and problem == "not_in":
            names = ()
        if i == 10 and problem == "between":
            names = (OLD,)
        if i == 22 and problem == "left":
            names = (BACKUP,)
        if i > 22 and problem in ("left", "rejected", "insufficient", "changed"):
            names = (BACKUP,)
        picks = tuple(p.orders.rank.Pick(s, industries[s], D(1), "income") for s in names)
        close = _Close(income=picks)
        close.watch = {
            s: Row(
                annual_cash=(D(".6") if s == NEW else D(".1"),)*3,
                liquidity=D(1), volatility=D(".05"), industry=industries[s],
            ) for s in SYMBOLS
        }
        if problem == "missing":
            close.watch[OLD] = None
        prev = None if i < 20 else frozenset(v.symbol for v in menus[DAYS[i-20]].close["income"])
        old = tuple(p.orders.rank.Pick(s, industries[s], D(1), "old") for s in names)
        menus[day] = r.base.Menu(day, old, close, prev)
    batch.inputs.events[DAYS[2]] = {OLD: ExDateEvent(D(".20"), D(), "cash_dividend")}
    if problem == "rejected":
        batch.inputs.quotes[NEW, DAYS[23]].open = D(11)
    if problem == "retry":
        batch.inputs.quotes[OLD, DAYS[22]].open = D(9)
    if problem == "insufficient":
        batch.inputs.quotes[NEW, DAYS[22]].close = D(100)
    if problem == "action":
        batch.inputs.events[DAYS[21]] = {NEW: ExDateEvent(D(".10"), D(), "cash_dividend")}
    return batch, menus


def _run(*, name=p.DIRECT, extra=False, stress=False, stop=30, interval=60, problem=None):
    batch, menus = _sample(problem)
    setup = r.study.ledger.Setup(name, interval, 0, extra, stress)
    book = r.Book(setup, batch.funds, trace=True)
    reference = r.base.Book(setup, batch.funds, trace=True) if name in r.CONTROL else None
    for d in DAYS[:stop]:
        queues = r.queues(None, None, None, menus[d])
        assert tuple(queues) == r.NAMES
        book.step(batch.day(d), queues)
        if reference:
            reference.step(batch.day(d), {name: menus[d]})
            assert book.rights_prefix() == reference.rights_prefix()
    row = book.outcome(DAYS[:stop])
    if reference:
        assert row == reference.outcome(DAYS[:stop])
    return r.encoded(row), menus


@pytest.mark.parametrize("extra,stress", r.LAYERS)
def test_first_open_slot_then_exchange_reprices_tax_and_both_cash_legs(extra, stress):
    row, _ = _run(extra=extra, stress=stress)
    other, _ = _run(extra=extra, stress=stress, interval=20)
    assert row["journal"] == other["journal"]
    event, = row["journal"]["exits"]
    assert event["signal"] == str(DAYS[21]) and event["evidence"]["earlier"] == str(DAYS[1])
    assert event["filled"][0] == event["replacement"]["signal"] == str(DAYS[22])
    assert event["replacement"]["status"] == "filled"
    assert event["replacement"]["day"] == str(DAYS[23])
    assert D(event["replacement"]["debit"]) <= D(event["sale"]["net"])
    assert D(event["sale"]["tax"]) == D(row["tax"]) == D(event["evidence"]["latent_tax"]) > 0
    assert row["trades"] == 10 and row["audit"]["peer_fills"] == 1
    assert OLD not in row["trace"]["holdings"] and NEW in row["trace"]["holdings"]
    assert event["evidence"]["quality"]["status"] == "dominant"


@pytest.mark.parametrize("name", r.CONTROL)
def test_existing_unmodified_h_and_base_paths(name):
    _run(name=name)


@pytest.mark.parametrize("problem", ["still_in", "not_in", "industry", "action"])
def test_no_sale_from_a_single_endpoint_or_nontradable_peer(problem):
    row, _ = _run(stop=22, problem=problem)
    assert not row["journal"]["exits"]


def test_intervening_list_status_and_missing_cash_do_not_invalidate_diagnostic():
    for issue in ("between", "missing"):
        row, _ = _run(problem=issue)
        assert row["journal"]["exits"][0]["signal"] == str(DAYS[21])
    assert r.ACTIVE == (p.DIRECT,)
    with pytest.raises(ValueError, match="stopped"):
        _run(name=p.PRIMARY)


@pytest.mark.parametrize("issue,status", [
    ("left", "left_queue"), ("changed", "industry_changed"), ("rejected", "rejected"),
    ("insufficient", "insufficient"),
])
def test_failed_substitution_is_not_backfilled_at_sale_close(issue, status):
    result, _ = _run(problem=issue)
    item, = result["journal"]["exits"]
    assert item["replacement"]["status"] == status
    assert item["fallback"]["symbol"] == BACKUP and item["fallback"]["day"] == str(DAYS[24])
    assert result["trades"] == 10
    assert item["replacement"]["signal"] == str(DAYS[22])


def test_sale_retries_are_not_funding_and_late_orders_remain_pending():
    item, = _run(problem="retry")[0]["journal"]["exits"]
    assert len(item["orders"]) == 2
    assert item["filled"][0] == str(DAYS[23]) and item["replacement"]["day"] == str(DAYS[24])
    pending, _ = _run(stop=22)
    assert pending["audit"]["exit_pending"] == pending["pending"] == 1
    assert "sale" not in pending["journal"]["exits"][0]
    after, _ = _run(stop=23)
    assert after["pending"] == 1 and after["audit"]["exit_pending"] == 0
    assert after["journal"]["exits"][0]["replacement"]["status"] == "pending"


def test_observation_cannot_change_h_and_a_changed_lag_is_detected():
    batch, menus = _sample()
    probes = r._Cohort(batch.funds, DAYS, 0, 0, continuous=True)
    for d in DAYS:
        probes.step(batch.day(d), menus[d])
    for probe in probes.probes:
        assert not probe.book.active.live and not probe.book.active.events
        assert probe.counts["dominant"] == probe.counts["direct"] == len(DAYS)-21
    assert len(probes.common[p.PRIMARY]) == len(probes.common[p.DIRECT]) == 1
    wrong = r._Probe(batch.funds, 0, False, False, True)
    for d in DAYS[:21]:
        wrong.step(batch.day(d), menus[d])
    menu = menus[DAYS[21]]
    with pytest.raises(ValueError, match="20-session"):
        wrong.step(batch.day(menu.day), r.base.Menu(menu.day, menu.old, menu.close, frozenset()))


def test_staggered_final_peer_opportunity_cannot_be_observed_or_ordered():
    batch, menus = _sample()
    cohort = r._Cohort(batch.funds, DAYS[:22], 0, 0, continuous=False)
    for d in DAYS[:22]:
        cohort.step(batch.day(d), menus[d])
    assert not any(cohort.common.values())
    assert cohort.proof({})["layers"]["strict_base"]["closes"] == 22
    for probe in cohort.probes:
        assert probe.counts["observations"] == probe.book.audit["entry_closes"] == 21
        assert len(probe.book.days) == 22 and not probe.book.pending
        assert not probe.counts["direct"] and not probe.counts["dominant"]
    longer = r._Cohort(batch.funds, DAYS[:23], 0, 0, continuous=False)
    for d in DAYS[:23]:
        longer.step(batch.day(d), menus[d])
    assert all(len(v) == 1 for v in longer.common.values())


@pytest.mark.parametrize("length", [2, 22, 23, 24])
def test_final_settlement_executes_orders_without_new_signal_or_replacement(length):
    batch, menus = _sample()
    setup = r.study.ledger.Setup(p.DIRECT, 60, 0, False, False)
    book = r.Book(setup, batch.funds)
    for d in DAYS[:length-1]:
        book.step(batch.day(d), {p.DIRECT: menus[d]})
    r._terminal(book, batch.day(DAYS[length-1]))
    row = book.outcome(DAYS[:length])
    assert row["trades"] == {2: 8, 22: 8, 23: 9, 24: 10}[length]
    assert row["audit"]["entry_closes"] == length-1 and not row["pending"]
    if length <= 22:
        assert not row["journal"]["exits"]
    else:
        item, = row["journal"]["exits"]
        assert item["sale"]["tax"] == row["tax"] > 0
        assert item["replacement"]["status"] == ("end_of_window" if length == 23 else "filled")
        if length == 23:
            assert item["replacement"]["signal"] is None


def test_cash_needs_each_year_and_exact_amount_after_costs():
    close = _sample()[1][DAYS[21]].close
    target = close.watch[NEW]

    def check():
        return p._quality(close, OLD, NEW, 500, 400, D(10))["status"]

    target.annual_cash = D(".50"), D(".10"), D(".50")
    assert check() == "cash_not_higher"
    target.annual_cash = D(".50"), D(".15"), D(".50")
    assert check() == "cash_below_cost"
    target.annual_cash = (D(".50"),)*3
    target.liquidity = D(".5")
    assert check() == "lower_liquidity"
    target.liquidity, target.volatility = D(1), D(".10")
    assert check() == "higher_volatility"
    target.volatility = None
    assert check() == "missing_liquidity_or_volatility"


def _staggered_case(stop=30, issue=None):
    batch, menus = _sample(issue)
    launch = staggered._Launch(batch.funds, DAYS[:stop], 0)
    for d in launch.days:
        launch.step(batch.day(d), menus[d])
    proof = {
        "cohorts": [None]*20+[launch.h.proof({})],
        "events": {k: list(v.values()) for k, v in launch.h.common.items()},
    }
    return launch, proof


@pytest.mark.parametrize("stop,status", [(22, None), (23, "end_of_window"), (24, "filled")])
def test_launch_uses_same_open_and_weights_as_h_and_authenticates_scope(stop, status):
    launch, proof = _staggered_case(stop)
    data = launch.result(proof)
    staggered._check_launch(r.encoded(data), launch.days, proof["cohorts"][20])
    for group in data["layers"].values():
        h, d = group[r.HOLD], group[p.DIRECT]
        assert h["first"] == d["first"] and h["full"] == d["full"]
        assert d["first"]["weight"] < 1 and d["full"]["weight"] < 1
        assert len(h["first"]["basket"]) == len(h["full"]["basket"]) == 8
        if status is None:
            assert not d["switches"] and h["path_sha256"] == d["path_sha256"]
        else:
            assert d["switches"][0]["status"] == status
    proof["cohorts"][20]["layers"]["strict_base"]["counts"]["observations"] += 1
    with pytest.raises(ValueError, match="H coverage"):
        launch.result(proof)


def test_launch_reports_year_weighted_intersections_excluding_broken_paths():
    launch, proof = _staggered_case()
    rows = [deepcopy(launch.result(proof)) for _ in range(4)]
    for offset, row in enumerate(rows):
        row.update(offset=offset, start=f"202{1+offset//2}-01-02")
        for path in row["layers"].values():
            path[staggered.B]["total"] = D()
            path[r.HOLD]["total"] = D(offset)/10
    rows[3]["layers"]["strict_stress"][p.DIRECT] = dict(
        blocked="unsupported", switches=[], first=None, full=None,
    )
    summary = staggered._summary(r.encoded(rows))
    assert summary["common"] == [0, 1, 2]
    arm = summary["layers"]["strict_base"]["pairs"][r.HOLD+"-"+staggered.B]
    assert arm["matched"]["n"] == 4 and arm["common"]["n"] == 3
    assert arm["common"]["metrics"]["total"]["mean"] == D(".1")
    assert arm["equal_years"]["total"]["mean"] == D(".125")
    assert arm["leave_one_year_out"][2021]["total"]["mean"] == D(".2")
    assert summary["layers"]["strict_stress"]["arms"][p.DIRECT]["blocked"] == {3: "unsupported"}
    assert summary["layers"]["strict_base"]["arms"][r.HOLD]["initial"]["first"]["unique_sets"] == 1


def test_unchanged_holdings_required_before_activation():
    batch, menus = _sample()
    launch = staggered._Launch(batch.funds, DAYS[:25], 0)
    launch.step(batch.day(DAYS[0]), menus[DAYS[0]])
    launch.books["strict_base"][p.DIRECT].cash -= 1
    with pytest.raises(ValueError, match="D diverged"):
        launch.step(batch.day(DAYS[1]), menus[DAYS[1]])


def test_staggered_preserves_existing_supplemental_priced_rights_only():
    batch, menus = _sample()
    batch.inputs.events[DAYS[15]] = {
        OLD: ExDateEvent(D(), D(), "unsupported", rights_terms=(D(".10"), D("7"))),
    }
    launch = staggered._Launch(batch.funds, DAYS[:30], 0)
    for d in launch.days:
        launch.step(batch.day(d), menus[d])
    proof = {
        "cohorts": [None]*20+[launch.h.proof({})],
        "events": {k: list(v.values()) for k, v in launch.h.common.items()},
    }
    row = launch.result(proof)
    summary = staggered._summary([row])
    assert summary["common"] == []
    for label in staggered.LAYERS:
        for arm in staggered.ARMS:
            values = row["layers"][label][arm]
            if label.startswith("strict"):
                assert OLD in values["blocked"] and "total" not in values
            else:
                assert "blocked" not in values and values["original_declined_rights"] == 1
                assert summary["layers"][label]["arms"][arm]["original_declined_rights"] == {0: 1}


@pytest.mark.parametrize("issue", [
    None, "missing", "left", "retry", "rejected", "insufficient", "changed", "between",
])
def test_peer_journal_reprices_completed_and_right_censored_exchanges(issue):
    for stop in (22, 23, 24, 30):
        row, menus = _run(problem=issue, stop=stop)
        period = audit.base._Period(DAYS[:stop], menus)
        counts, _, _ = audit._account(row, period)
        assert counts["peer"]["signals"] == 1
        assert counts["peer"]["fills"] == sum(bool(x["filled"]) for x in row["journal"]["exits"])


@pytest.mark.parametrize("part,field,value", [
    ("evidence", "prior_rank", 2), ("evidence", "held_since", str(DAYS[2])),
    ("evidence", "earlier", str(DAYS[2])), ("evidence", "sale_net", "1.00"),
    ("evidence", "reserve", "0"), ("evidence", "industry", "other"),
    ("sale", "tax", "0"), ("sale", "net", "999999"),
    ("replacement", "status", "rejected"), ("replacement", "budget", "999999"),
    ("replacement", "debit", "1"), ("replacement", "day", str(DAYS[22])),
])
def test_peer_journal_rejects_unlinked_funding_and_date_changes(part, field, value):
    row, menus = _run()
    row["journal"]["exits"][0][part][field] = value
    with pytest.raises(ValueError):
        audit._account(row, audit.base._Period(DAYS[:30], menus))


def test_journal_requires_actual_fallback_after_loss_of_candidate():
    row, menus = _run(problem="left")
    row["journal"]["exits"][0]["fallback"]["symbol"] = NEW
    with pytest.raises(ValueError, match="fallback"):
        audit._account(row, audit.base._Period(DAYS[:30], menus))


def test_grant_flag_cannot_bypass_an_existing_stock_trace():
    row, menus = _run()
    row["grants"] = 1
    row["holdings_sha256"] = "9"*64
    with pytest.raises(ValueError, match="stock trace"):
        audit._account(row, audit.base._Period(DAYS[:30], menus))
    row["trace"]["stock"]["grant_events"] = 1
    row["stock_actions"] = r.digest(row["trace"]["stock"])
    with pytest.raises(ValueError, match="stock trace"):
        audit._account(row, audit.base._Period(DAYS[:30], menus))


@pytest.mark.parametrize("key", ("first", "full"))
def test_staggered_rejects_duplicated_bad_weights_after_encoding(key):
    launch, proof = _staggered_case()
    data = r.encoded(launch.result(proof))
    for row in data["layers"]["strict_base"].values():
        row[key]["basket"][OLD]["weight"] = "0.999"
    with pytest.raises(ValueError, match="weights|outlay"):
        staggered._check_launch(data, launch.days, proof["cohorts"][20])


def test_staggered_archive_requires_external_authentication_and_recomputed_summary(monkeypatch):
    batch, menus = _sample()
    days = DAYS[:19]
    raw = dict(costs={"personal": "fixture"}, rules={"plan": "fixture"})
    # Seventeen short launches. Keep each independent clock and use synthetic signatures only.
    monkeypatch.setattr(r, "STARTS", tuple(range(17)))
    monkeypatch.setattr(r, "LENGTH", 3)
    monkeypatch.setattr(r, "BODY", r.base.archives._canonical(raw))
    monkeypatch.setattr(r, "rules", lambda rules: rules)
    proof = dict(cohorts=[None]*20, events={p.PRIMARY: [], p.DIRECT: []})
    data = []
    for offset in r.STARTS:
        launch = staggered._Launch(batch.funds, days, offset)
        for d in launch.days:
            launch.step(batch.day(d), menus[d])
        item = launch.h.proof({})
        proof["cohorts"].append(item)
        data.append(launch.result(dict(proof, cohorts=[None]*20+[item])))
    proof.update(
        source_sha256=r.BODY, panel_sha256=r.base.PANEL, version=r.SCOPE_VERSION, plan=r.PLAN,
        control_accounts=80, zero_return_screen=True, tariff="huaxin", include_dominance=False,
        support={k: r._support(v) for k, v in proof["events"].items()},
        cohorts_sha256=r.digest(proof["cohorts"]), events_sha256=r.digest(proof["events"]),
        calendar_sha256=r.digest(days),
    )
    monkeypatch.setattr(r, "SCOPE", r.base.archives._canonical(r.encoded(proof)))
    record = r.encoded(dict(
        version=staggered.VERSION, plan=staggered.PLAN, scope_sha256=r.SCOPE,
        source_sha256=r.BODY, rules_sha256=r.digest(raw["rules"]), sessions=r.LENGTH,
        calendar_sha256=r.digest(days), starts=r.STARTS, added_non_subscription=False,
        diagnostic_only=True, automatic_promotion=False, costs=raw["costs"],
        accounts=data, accounts_sha256=r.digest(data), summary=staggered._summary(data),
    ))
    body = r.base.archives._canonical(record)
    args = record, days, raw, r.encoded(proof)
    assert staggered.verify(*args, body=body) == record["summary"]
    record["summary"]["common"] = []
    with pytest.raises(ValueError, match="different authenticated"):
        staggered.verify(*args, body=body)
    with pytest.raises(ValueError, match="annual summary"):
        staggered.verify(*args, body=r.base.archives._canonical(record))
