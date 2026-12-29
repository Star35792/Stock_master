"""No external sources or archive reads. Real one-seat stock books over synthetic closes."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import annual_peer_selection as p
from tests.test_bank_stock_policy import BANK, _report as bank
from tests.test_disclosed_stock_policy import DAY, SECTOR, SYMBOLS, _menu, _report
from tests.test_mixed_cash_account import DAYS, S, environment
from tests.test_replay_bank_stock import _receipts
from tests.test_replay_disclosed_stock import _menus, _rules

A, B, C, E = SYMBOLS[:4]
base, study = p.base, p.study


def test_peer_product_is_bounded_read_back_and_immutable(tmp_path, monkeypatch):
    from scripts.research.replay_pure_stock import _store

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data/backtests").mkdir(parents=True)
    stamp = "20261228-1905"
    for _ in range(2):
        _store(stamp, "peers", {"research_only": True}, 200)
    with pytest.raises(ValueError, match="different experiment"):
        _store(stamp, "peers", {}, 200)
    with pytest.raises(ValueError, match="bounded"):
        _store(stamp, "peers", {}, 2)
    with pytest.raises(ValueError, match="approved"):
        _store(stamp, "../peers", {}, 200)


def _reports(route, symbols, year=2024):
    weak, strong = symbols[:len(symbols)//2], symbols[len(symbols)//2:]
    make = bank if route == "bank" else _report
    below = dict(npl_ratio=D(2)) if route == "bank" else dict(act_cash_flow_net=D(96))
    return {
        s: make(s, year=year, batch_id=i+1, **(below if s in weak else {}))
        for i, s in enumerate((*weak, *strong))
    }


@pytest.mark.parametrize("route", p.ROUTES)
def test_first_disagreement_per_fiscal_year_in_original_order_including_right_censor(route):
    dates = [DAY+timedelta(days=i) for i in range(61)] + [DAY.replace(year=2026)]
    names = (A, B, C, E)
    sector = dict.fromkeys(names, BANK if route == "bank" else SECTOR)
    menus = dict.fromkeys(dates, _menu(DAY, {}, names=()))
    for i in (1, 2, 61):
        menus[dates[i]] = _menu(
            dates[i], _reports(route, names, 2025 if i == 61 else 2024), names=names, sector=sector,
        )
    plan = p._schedule(dates, menus, menus)
    events = plan["events"]
    assert [(e["quality"]["symbol"], e["peer"]["symbol"]) for e in events] == [
        (C, A), (E, B), (C, A), (E, B),
    ]
    assert events[0]["through"] == dates[-1] and events[0]["quality"]["rank"] == 3
    assert all(e["tail"] and e["through"] is None for e in events[2:])
    assert plan["totals"][route]["paired"] == 4
    assert plan["totals"][route]["quality_already_used"] == 2
    assert plan["totals"][route]["tail"] == 2


def test_same_industry_and_year_only_unmatched_names_are_not_used():
    days = [DAY+timedelta(days=i) for i in range(65)]
    reports = _reports("ordinary", (A, B, C, E))
    reports[C] = _report(C, year=2023)
    menu = _menu(DAY, reports, names=(A, B, C, E))
    seen = set()
    events, facts = p._match("ordinary", menu, seen, 0, days)
    assert facts["quality_no_same_year_peer"] == facts["peer_unequal_remaining"] == 1
    assert (events[0]["quality"]["symbol"], events[0]["peer"]["symbol"]) == (E, A)
    assert seen == {(E, 2024), (A, 2024)}
    events, facts = p._match("ordinary", menu, seen, 0, days)
    assert not events and facts["peer_peer_already_used"] == 1
    reports[B] = _report(B, year=2023, act_cash_flow_net=D(0))
    events, _ = p._match("ordinary", menu, seen, 0, days)
    assert (events[0]["quality"]["symbol"], events[0]["peer"]["symbol"]) == (C, B)
    assert events[0]["fiscal_year"] == 2023


@pytest.mark.parametrize("route", p.ROUTES)
def test_no_candidate_separates_report_gaps_profit_and_quality(route):
    names = SYMBOLS[:5]
    make = bank if route == "bank" else _report
    reports = {
        B: make(B, parent_holder_net_profit=None), C: make(C, parent_holder_net_profit=D(-1)),
        E: _reports(route, (E, A))[E],
    }
    industry = BANK if route == "bank" else SECTOR
    menu = _menu(DAY, reports, names=names, sector=dict.fromkeys(names, industry))
    events, counts = p._match(route, menu, set(), 0, DAYS)
    assert not events and not counts["different"]
    assert counts["missing_report"] == 2 and counts["in_scope"] == 5
    assert counts["incomplete"] == counts["profit_rejected"] == counts["profit_only"] == 1


def _market(days, sector=SECTOR):
    src = environment()
    bar = vars(src.inputs.quotes[S, DAYS[0]])
    prices = {
        (s, d): Row(**dict(bar, symbol=s, trade_date=d)) for s in (A, B) for d in days
    }
    prices[B, days[60]].close = D("10.50")
    inputs = Row(
        quotes=prices, suspended_days=frozenset(), marks={},
        industries={d: {A: sector, B: sector} for d in days},
        events={days[4]: {B: ExDateEvent(D(".10"), D(), "cash_dividend")}},
    )
    policy = Row(
        status=dict.fromkeys(prices, "normal"),
        bands=dict.fromkeys(prices, ("inferred_pre_close", D(11), D(9))),
    )
    funds = Row(
        listings=dict.fromkeys(src.funds.listings, days[0]), days=days,
        suspended=frozenset(), events={}, bars={}, sha256="funds",
    )
    return study.venue.Batch(src.catalog, inputs, policy, None, funds, {}, days, {}, frozenset())


def _run(route, problem=None):
    days = [DAY+timedelta(days=i) for i in range(61)]
    sector = BANK if route == "bank" else SECTOR
    batch = _market(days, sector)
    menu = _menu(DAY, _reports(route, (A, B)), names=(A, B), sector={A: sector, B: sector})
    events, _ = p._match(route, menu, set(), 0, days)
    legs = p._start(events[0], menu, batch.funds)
    if problem == "reject":
        batch.inputs.quotes[B, days[1]].open = D(11)
    elif problem == "expensive":
        batch.inputs.quotes[B, days[0]].close = D(80)
    elif problem == "action":
        batch.inputs.events[days[8]] = {B: ExDateEvent(D(), D(), "unsupported")}
    for day in days:
        p._step(legs, batch.day(day))
    return events[0], p._settle(legs, days)


@pytest.mark.parametrize("route", p.ROUTES)
def test_one_real_auction_and_no_maturity_sale_or_unpaid_tax_deduction(route):
    _, results = _run(route)
    assert set(results) == set(p.SCENARIOS)
    for key, pair in results.items():
        a, b = pair["quality"], pair["peer"]
        assert a["held_closes"] == 60 and a["day"] == DAY+timedelta(days=1)
        assert a["principal"] == b["principal"] == D(5000)
        assert a["fees"]["commission"] == 1
        assert a["net"] == a["cash"] + a["marked"] + a["receivable"]
        assert a["pnl"] == D(300)-a["friction"] and not a["tax"]
        assert D(a["dividends"]) == 50
        assert pair["delta"] == D(300)/6250
        assert pair["per_principal"] == D(300)/5000
        assert a["fees"]["impact"] == (D(25) if key.endswith("stress") else D("7.5"))


@pytest.mark.parametrize("problem", ["reject", "expensive", "action"])
def test_expensive_rejected_or_blocked_are_not_refilled_replaced_or_imputed(problem):
    event, results = _run("ordinary", problem)
    summary = p._summarize(_plan(event), {0: results})
    if problem == "action":
        assert summary["status"] == "no_common_complete"
        assert "blocked" in results["strict_base"]["quality"]
        assert "delta" not in results["strict_base"]
    else:
        assert summary["status"] == "no_common_double_fill"
        assert summary["coverage"]["common"]["events"] == 1
        assert summary["coverage"]["fills"]["strict_base"] == {"peer_only": 1}
        for pair in results.values():
            a = pair["quality"]
            assert a["net"] == 50000 and not a["filled"] and not a["held_closes"]
            assert a["sent"] == (problem == "reject")
            assert pair["delta"] > 0 and "per_principal" not in pair


def _plan(*events):
    return dict(
        events=list(events), totals={
            k: dict(different=1, changed_days=1, paired=sum(e["route"] == k for e in events))
            for k in p.ROUTES
        },
    )


def _sample(spec):
    events, results = [], {}
    for i, (year, sector, net, normalized) in enumerate(spec):
        events.append(dict(
            year=year, fiscal_year=year-1, tail=False, industry=sector,
            route="bank" if sector == BANK else "ordinary",
            quality=dict(symbol=SYMBOLS[2*i]), peer=dict(symbol=SYMBOLS[2*i+1]),
        ))
        results[i] = {
            k: dict(
                delta=D(net), per_principal=D(normalized),
                quality=dict(outcome="filled", filled=True),
                peer=dict(outcome="filled", filled=True),
            ) for k in p.SCENARIOS
        }
    return _plan(*events), results


def test_annual_and_industry_weights_not_pooled_and_both_sides_must_be_complete():
    plan, paths = _sample([
        (2021, BANK, 1, 1), (2021, BANK, 3, 3), (2021, "X", 6, 6),
        (2022, BANK, 3, 3), (2023, "Y", 2, 2),
    ])
    report = p._summarize(plan, paths)
    assert report["status"] == "positive_historical_diagnostic_only"
    metric = report["metrics"]["strict_base"]["seat"]
    assert metric["yearly"] == {"2021": 4, "2022": 3, "2023": 2}
    assert metric["mean"] == 3 and metric["median"] == 3
    assert metric["leave_year"]["2021"] == D("2.5")
    impaired = paths[4]["strict_stress"]
    del impaired["delta"], impaired["per_principal"]
    impaired["peer"]["blocked"] = "interrupted"
    report = p._summarize(plan, paths)
    assert report["status"] == "insufficient_signal_years"
    assert report["coverage"]["common"]["events"] == 4
    assert report["coverage"]["complete_per_settlement"] == {"strict": 4, "supplemental": 5}
    assert report["metrics"]["supplemental_base"]["seat"]["mean"] == D("3.5")
    del paths[0]["strict_stress"]
    with pytest.raises(ValueError, match="missing a cost"):
        p._summarize(plan, paths)


def test_one_issuer_or_one_year_or_lower_exposure_cannot_drive_a_positive_call():
    plan, paths = _sample([(2021, BANK, 8, 8), (2022, BANK, -1, -1), (2023, BANK, -1, -1)])
    result = p._summarize(plan, paths)
    assert result["status"] == "unstable_increment"
    assert result["metrics"]["strict_base"]["seat"]["not_positive_without"] == [A, B]
    paths[0]["supplemental_stress"]["per_principal"] = D(2)
    assert p._summarize(plan, paths)["status"] == "nonpositive_increment"
    plan, paths = _sample([(2021, BANK, 2, 2), (2022, BANK, 1, 1), (2023, BANK, 3, 3)])
    for event in plan["events"]:
        event["quality"]["symbol"] = A
    assert p._summarize(plan, paths)["status"] == "unstable_increment"
    plan["events"][0]["tail"] = True
    with pytest.raises(ValueError, match="unexpected tail"):
        p._summarize(plan, paths)


def test_absent_pairs_and_tail_only_are_not_scores():
    plan = _plan()
    assert p._summarize(plan, {})["status"] == "no_pair"
    for channel in p.ROUTES:
        plan["totals"][channel]["different"] = 0
    assert p._summarize(plan, {})["status"] == "no_disagreement"
    tail = _plan(dict(tail=True, route="bank"))
    assert p._summarize(tail, {})["status"] == "all_right_censored"


def _inputs(monkeypatch, *, disagreement=True):
    days = [date(2021, 1, 18)+timedelta(days=i) for i in range(1439)] + [date(2026, 12, 25)]
    menus = _menus(days, (A, B), drop=True)
    source = _rules(menus)
    records = dict.fromkeys(days, {})
    records[days[0]] = _reports("ordinary", (A, B), 2019) if disagreement else {}
    enriched, receipt = p.annual.prepare(menus, records)
    benriched, bank_receipt = p.banks.prepare(menus, dict.fromkeys(days, {}))
    cfg = p.annual.rules(source, receipt, dict(
        _receipts(), screen=dict(p.annual.notices.SCREEN_BINDING),
    ))
    bcfg = p.banks.rules(source, bank_receipt, _receipts())
    monkeypatch.setattr(base, "PANEL", p.digest(source["panel"]))
    batch = _market(days)
    proof = dict(funds=batch.funds.sha256)
    h = Row(
        days=days, proof=proof, funds=batch.funds,
        tape=dict.fromkeys(days, ((), dict.fromkeys(study.ranks.STOCKS, ()))),
        verify_derived=lambda: None, verify=lambda: None,
    )
    monkeypatch.setattr(base.report.panel, "INPUT_SHA", p.digest(proof))

    def batches(history, required, *, start, distribution, extra_stocks):
        assert history is h and start == days[0] and distribution.sha256 == study.PRICE_PROOF
        assert extra_stocks is menus and required() == set()
        yield replace(batch, days=days[:1], proof=dict(segment=1))
        assert required() == {A, B}
        yield replace(batch, days=days[1:60], proof=dict(segment=2))
        assert required() == {A, B}
        yield replace(batch, days=days[60:], proof=dict(segment=3))
        assert required() == set()

    def issuer():
        assert disagreement
        return Row(sha256=study.PRICE_PROOF)

    monkeypatch.setattr(study.venue, "batches", batches)
    monkeypatch.setattr(study.distribution, "load_distribution", issuer)
    return h, menus, enriched, benriched, cfg, bcfg


def test_self_consistent_ordinary_source_still_needs_the_frozen_version_screen(monkeypatch):
    _, menus, enriched, benriched, _, bcfg = _inputs(monkeypatch)
    no_screen = p.annual.rules(_rules(menus), p.annual.evidence(enriched), _receipts())
    with pytest.raises(ValueError, match="version screen"):
        p.schedule(menus, enriched, benriched, no_screen, bcfg)


def test_end_to_end_synthetic_calendar_order_carry_and_offline_digest(monkeypatch):
    args = _inputs(monkeypatch)
    # Equivalent immutable closes from a second base preparation have identical content.
    args[1][args[0].days[0]] = deepcopy(args[1][args[0].days[0]])
    updates = []
    result = p.diagnose(*args, progress=lambda *args: updates.append(args))
    assert result["plan"] == p.PLAN and result["pit_verified"] is False
    assert [(n, completed) for n, _, completed in updates] == [(1, 0), (60, 0), (1440, 1)]
    event, = result["events"]
    assert event["signal"] == "2021-01-18" and event["fiscal_year"] == 2019
    assert result["summary"]["status"] == "insufficient_signal_years"
    assert result["summary"]["coverage"]["both_filled"]["events"] == 1
    assert p.digest(result["paths"]) == result["paths_sha256"]
    assert p.digest(result["events"]) == result["events_sha256"]
    assert p.digest(result["daily"]) == result["daily_sha256"]
    assert result["totals"]["ordinary"]["profit_only"] == 1
    assert result == json.loads(json.dumps(result))
    saved = deepcopy(args[-1])
    args[-1]["filing_provenance"]["ex_post"] = False
    with pytest.raises(ValueError):
        p.schedule(*args[1:])
    args[-1].update(saved)
    args[0].proof["funds"] = "different"
    with pytest.raises(ValueError, match="cost, account or market"):
        p.diagnose(*args)


def test_no_disagreement_skips_action_and_market_loading(monkeypatch):
    result = p.diagnose(*_inputs(monkeypatch, disagreement=False))
    assert result["summary"]["status"] == "no_disagreement"
    assert result["paths"] == result["events"] == result["batches"] == []
