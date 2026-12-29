"""Synthetic valuation paths and real stock books. No market or archive reads."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import bank_stock_market as bank_source, pure_entry_counterfactual as p
from tests.test_annual_peer_selection import BANK, DAY, SECTOR, B, _market, _reports
from tests.test_replay_disclosed_stock import _menus, _rules
from tests.test_replay_pure_transition import _source

base, peers = p.base, p.peers


def _clock(*, bank=False):
    if not bank:
        return _source()
    fields = _source()
    del fields["screen"]
    return dict(
        fields, version=bank_source.filings.BANK_VERSION, shortlist_scope_sha256=bank_source.SCOPE,
        industry_audit=dict(mismatched=0, unclassified=0, overlapping_days=0),
    )


def _panel(days, *, route="ordinary", later=3, year=2024, expire=False):
    industry = BANK if route == "bank" else SECTOR
    menus = _menus(days, (B,))
    item = _reports(route, (B,), year)[B]
    reports = {}
    for i, (day, menu) in enumerate(menus.items()):
        current = year == day.year-1 or day.month <= 4 and year == day.year-2
        reports[day] = {B: item} if current and (not expire or i < 2) else {}
        picks = {
            k: tuple(replace(v, industry=industry) for v in queue)
            for k, queue in menu.close.items()
        }
        watch = menu.close.watch[B]._replace(
            industry=industry, annual_cash=(D(".6"),)*3, peer_yield=F(5, 100),
            conservative=F(3, 49) if i >= later else F(3, 50),
        )
        menus[day] = replace(menu, close=replace(menu.close, queues=picks, watch={B: watch}))
    empty = dict.fromkeys(days, {})
    ordinary, info = peers.annual.prepare(menus, reports if route == "ordinary" else empty)
    bank, binfo = peers.banks.prepare(menus, reports if route == "bank" else empty)
    rules = _rules(menus)
    cfg = peers.annual.rules(rules, info, _clock())
    bcfg = peers.banks.rules(rules, binfo, _clock(bank=True))
    return menus, ordinary, bank, cfg, bcfg


def _trial(route="ordinary", *, later=3, action=None, reject=None, expire=False):
    days = [DAY+timedelta(days=i) for i in range(61)]
    menus, ordinary, bank, *_ = _panel(days, route=route, later=later, expire=expire)
    sources = dict(ordinary=ordinary, bank=bank)
    case = _market(days, BANK if route == "bank" else SECTOR)
    case.inputs.events = {}
    if action is not None:
        i, event = action
        case.inputs.events[days[i]] = {B: event}
    if later < 60:
        case.inputs.quotes[B, days[later]].close = D("9.80")
        case.inputs.quotes[B, days[later+1]].open = D("9.70")
    if reject is not None:
        case.inputs.quotes[B, days[reject]].open = D(11)
    plan = p.encoded(p._schedule(days, sources))
    event, = plan["events"]
    trial = p._Trial(event, menus[days[0]], case.funds)
    for i, day in enumerate(days):
        menu = sources[route][day]
        trial.step(case.day(day), menu, p._queue(route, menu), i)
    return plan, trial.result(days)


@pytest.mark.parametrize("route", p.ROUTES)
def test_same_stock_same_end_date_original_personal_rates_and_next_opens(route):
    plan, row = _trial(route)
    assert plan["selected"] == plan["upper"]["count"] == 1
    assert not plan["possible"] and row["decision"]["index"] == 3
    for key, pair in row["scenarios"].items():
        a, b = pair["now"], pair["wait"]
        assert a["filled"] and b["filled"] and b["held_closes"] == 57 and a["held_closes"] == 60
        assert a["day"] == DAY+timedelta(days=1) and b["day"] == DAY+timedelta(days=4)
        assert a["price"] == D(10) and b["price"] == D("9.70")
        assert a["fees"]["commission"] == b["fees"]["commission"] == 1
        assert a["fees"]["impact"] == (25 if key.endswith("stress") else D("7.5"))
        assert pair["direct"] == (b["net"]-a["net"])/6250 and pair["unit_saving"] > 0
        assert pair["per_principal"] > 0 and not pair["missed_dividends"]


@pytest.mark.parametrize("i", [0, 1, 2, 3])
def test_action_at_anchor_or_before_inclusive_trigger_ends_wait_even_if_price_looks_better(i):
    plan, row = _trial(action=(i, ExDateEvent(D(".10"), D(), "cash_dividend")))
    assert plan["upper"]["count"] == 1
    assert row["decision"]["status"] == "action" and row["decision"]["index"] == i
    for pair in row["scenarios"].values():
        assert not pair["wait"]["sent"] and pair["wait"]["net"] == p.CAPITAL
        if i >= 2:
            assert pair["missed_dividends"] == D(50)


def test_next_open_action_rejection_does_not_rewrite_earlier_observable_signal():
    _, row = _trial(action=(4, ExDateEvent(D(".1"), D(), "cash_dividend")))
    assert row["decision"]["status"] == "trigger" and row["decision"]["index"] == 3
    for pair in row["scenarios"].values():
        assert pair["wait"]["sent"] and not pair["wait"]["filled"]
        assert pair["wait"]["outcome"] == "action_or_halt" and "unit_saving" not in pair


def test_rights_interruption_on_immediate_leg_is_not_imputed():
    plan, row = _trial(action=(2, ExDateEvent(D(), D(), "unsupported", (D(".2"), D(5)))))
    strict = row["scenarios"]["strict_base"]
    assert "blocked" in strict["now"] and "direct" not in strict
    support = p._summary(plan, {0: row})
    assert support["coverage"]["common"]["count"] == 0
    assert support["coverage"]["interrupted_legs"]


@pytest.mark.parametrize("later, expired, expected", [
    (20, False, "trigger"), (21, False, "expired"), (3, True, "unavailable"),
])
def test_confirmation_deadline_inclusive_and_no_second_chance_after_missing_original(
    later, expired, expected,
):
    _, result = _trial(later=later, expire=expired)
    assert result["decision"]["status"] == expected
    assert result["scenarios"]["strict_base"]["wait"]["filled"] == (expected == "trigger")


def test_rejected_immediate_or_delayed_purchase_remains_idle_without_replacement():
    for i, side in ((1, "now"), (4, "wait")):
        _, row = _trial(reject=i)
        for pair in row["scenarios"].values():
            assert pair[side]["sent"] and not pair[side]["filled"]
            assert pair[side]["net"] == p.CAPITAL and pair[side]["held_closes"] == 0
            assert "unit_saving" not in pair


def test_calendar_crossing_ends_the_wait_and_new_fiscal_year_is_not_reanchored():
    dates = [date(2025, 12, 30)+timedelta(days=i) for i in range(80)]
    _, normal, bank, *_ = _panel(dates)
    event, = p._schedule(dates, dict(ordinary=normal, bank=bank))["events"]
    assert event["upper"] == dict(status="year_boundary", day="2026-01-01", index=2)
    dates = [date(2025, 2, 1)+timedelta(days=i) for i in range(160)]
    menus, *_ = _panel(dates, year=2023)
    old, new = (_reports("ordinary", (B,), y)[B] for y in (2023, 2024))
    records = {d: {B: old if i < 45 else new} for i, d in enumerate(dates)}
    revised, _ = peers.annual.prepare(menus, records)
    plan = p._schedule(dates, {"ordinary": revised})
    assert plan["selected"] == plan["counts"]["ordinary"]["overlap"] == 1
    assert plan["events"][0]["fiscal_year"] == 2023


def test_relative_value_and_unchanged_issuer_proof_are_both_required():
    days = [DAY+timedelta(days=i) for i in range(61)]
    menus, normal, *_ = _panel(days)
    event, = p._schedule(days, {"ordinary": normal})["events"]
    first, current = (menus[d].close.watch[B] for d in [days[0], days[3]])
    candidate = normal[days[3]]
    for watch, status in (
        (current._replace(peer_yield=F(62, 1000)), None),
        (current._replace(peer_yield=F(52, 1000)), None),
        (current._replace(conservative=first.conservative), None),
        (current._replace(annual_cash=(D(1),)*3), "changed_cash"),
        (current._replace(industry="different"), "changed_industry"),
    ):
        data = replace(candidate, close=replace(candidate.close, watch={B: watch}))
        answer = p._check(event, first, data, {B: 1}, 3)
        assert (answer["status"] if answer else None) == status
    changed = replace(candidate, reports={B: replace(candidate.reports[B], batch_id=555)})
    assert p._check(event, first, changed, {B: 1}, 3)["status"] == "changed_report"
    assert p._check(event, first, candidate, {}, 3) is None


def _sample(size=30):
    plan, row = _trial()
    base_event, = plan["events"]
    events, rows = [], {}
    for i in range(size):
        stamp = date(2021+i//10, 2, i % 10+1)
        events.append(dict(
            base_event, signal=str(stamp), year=stamp.year, symbol=f"6000{i % 10:02d}.SH",
        ))
        rows[i] = deepcopy(row)
    return dict(events=events), rows


def test_positive_yearly_means_require_wait_advantage_and_lower_per_share_cost():
    plan, rows = _sample()
    _, no_signal = _trial(later=21)
    rows[0] = no_signal
    report = p._summary(plan, rows)
    assert report["status"] == "positive_historical_timing_diagnostic_only"
    stats = report["scenarios"]["strict_base"]
    assert stats["direct"]["n"] == 30 and stats["unit_saving"]["n"] == 29
    assert stats["attribution"]["no_signal"]["n"] == 1
    assert stats["attribution"]["no_signal"]["contribution"] < 0
    total = sum(v["contribution"] for v in stats["attribution"].values())
    assert abs(stats["direct"]["mean"]-total) < D("1e-25")
    for row in rows.values():
        pair = row["scenarios"]["strict_stress"]
        if "unit_saving" in pair:
            pair["unit_saving"] = D()
    assert p._summary(plan, rows)["status"] == "no_joint_benefit"


@pytest.mark.parametrize("fault", ["sample", "year", "names", "triggers", "fills"])
def test_small_or_concentrated_samples_do_not_publish_performance(fault):
    plan, rows = _sample(29 if fault == "sample" else 30)
    if fault == "year":
        for event in plan["events"]:
            event["year"] = 2025
    elif fault == "names":
        for event in plan["events"]:
            event["symbol"] = B
    elif fault in ("triggers", "fills"):
        _, changed = _trial(later=21) if fault == "triggers" else _trial(reject=4)
        rows.update(dict.fromkeys(range(16), changed))
    result = p._summary(plan, rows)
    assert result["status"] == "insufficient_evidence" and result["failed"]
    assert "scenarios" not in result
    archive = p._evidence(rows, result)
    for record in archive:
        for pair in record["scenarios"].values():
            assert set(pair) == {"now", "wait"}
            for leg in pair.values():
                assert not {"net", "pnl", "marked", "drawdown", "price"}.intersection(leg)


def _fixture(monkeypatch):
    days = [date(2021, 1, 18)+timedelta(days=i) for i in range(1439)] + [date(2026, 12, 25)]
    menus, normal, bank, cfg, bcfg = _panel(days, year=2019)
    monkeypatch.setattr(base, "PANEL", cfg["panel_sha256"])
    batch = _market(days)
    batch.inputs.events.clear()
    proof = dict(funds=batch.funds.sha256)
    study = p.study
    h = Row(
        days=days, proof=proof, funds=batch.funds,
        tape=dict.fromkeys(days, ((), dict.fromkeys(study.ranks.STOCKS, ()))),
        verify_derived=lambda: None, verify=lambda: None,
    )
    monkeypatch.setattr(base.report.panel, "INPUT_SHA", p.digest(proof))

    def batches(history, required, *, start, distribution, extra_stocks):
        assert history is h and start == days[0] and not required()
        assert distribution.sha256 == study.PRICE_PROOF and extra_stocks is menus
        yield replace(batch, days=days[:2])
        assert required() == {B}
        yield replace(batch, days=days[2:61])
        assert not required()
        yield replace(batch, days=days[61:])

    monkeypatch.setattr(study.venue, "batches", batches)
    monkeypatch.setattr(
        study.distribution, "load_distribution", lambda: Row(sha256=study.PRICE_PROOF),
    )
    return h, menus, normal, bank, cfg, bcfg


def test_calendar_ledger_and_issuer_clocks_reconcile_before_reporting_one_filled_pair(monkeypatch):
    args = _fixture(monkeypatch)
    updates = []
    result = p.diagnose(*args, progress=lambda *args: updates.append(args))
    assert [r[2] for r in updates] == [0, 1, 1]
    assert result == json.loads(json.dumps(result))
    assert result["events_sha256"] == p.digest(result["events"])
    assert result["records_sha256"] == p.digest(result["records"])
    summary = result["summary"]
    assert summary["status"] == "insufficient_evidence"
    assert summary["coverage"]["double_fills"]["count"] == 1
    assert result["clocks"]["ordinary"]["local_documents"] == 0
    changed = deepcopy(args[4])
    changed["filing_provenance"]["local_clock"]["documents"] = 1
    with pytest.raises(ValueError, match="strict"):
        p._clock(changed)
    with pytest.raises(ValueError):
        p.schedule(*args[1:4], changed, args[5])
