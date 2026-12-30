"""Screened projection, archived controls, rights twins and offline journal integrity."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import (
    pure_transition_journal as journal,
    replay_pure_rights as rights,
    replay_pure_transition as r,
)
from tests import test_replay_pure_rights as miniature
from tests.test_annual_disclosure_increment import DAY, A, _changed, _market
from tests.test_compare_pure_stock import _data
from tests.test_disclosed_stock_policy import DAYS, SECTOR, S, _report
from tests.test_pure_stock_journal import _empty_result
from tests.test_replay_bank_stock import _receipts
from tests.test_replay_disclosed_stock import _fixture, _menus, _rules, _window

p, base, f = r.policy, r.base, r.projection.filings
case, proofs, mini = miniature.case, miniature.proofs, miniature.study


def _source():
    return dict(
        _receipts(), version=f.VERSION, screen=dict(r.notices.SCREEN_BINDING),
        directory=dict(selection=r.notices.SCREENED_DIRECTORY), timing="close_after_announcement",
        shortlist_scope_sha256=r.projection.SCOPE, local_clock=dict(strict=True, documents=0),
        reconstructed=dict(strict=False), issues={},
    )


@pytest.mark.parametrize("stop, withdrawn", [
    (date(2021, 4, 30), True), (date(2021, 5, 1), True),
    (date(2021, 5, 5), True), (date(2021, 5, 6), False),
])
def test_old_report_version_while_exchange_closed_for_may_holiday(monkeypatch, stop, withdrawn):
    day = date(2021, 4, 30)
    following = date(2021, 5, 6)
    m = _market((A,), (2019, 2020), day=day)
    _changed(m, 2020, adjusted_parent_profit=D(-5))
    raw = dict(m.proof, values_sha256=f._value_digest(m.originals))
    raw.pop("screen", None)
    m = replace(m, proof=raw)
    revision = Row(symbol=A, year=2019, day=stop, article="123456789", kind="revision")
    records = {}
    for key, entry in m.directory.items():
        first = Row(symbol=A, year=key[1], day=entry.day, article=entry.official_id, kind="summary")
        records[f"{A}/{key[1]}"] = r.notices._case(key, entry, [(first, 3), (revision, 4)])
    expected = f.store.digest(records)
    monkeypatch.setattr(r.notices, "COMPARISON", expected)
    # Bind the synthetic issuer's exact expected edition and receipt, not production hashes.
    amended = dict(m.directory)
    amended[A, 2019] = replace(amended[A, 2019], invalidated=stop)
    changes = [(f"{A}/2019", None, stop, ((stop, revision.article, 4),))]
    monkeypatch.setattr(r.notices, "SCREENED_DIRECTORY", r.notices.issuer.signature(amended))
    monkeypatch.setattr(r.notices, "SCREEN_BINDING", dict(
        r.notices.SCREEN_BINDING, comparison_sha256=expected,
        changes_sha256=f.store.digest(changes),
    ))
    # screened_directory now takes its comparison directly from the directory helper.
    monkeypatch.setattr(r.notices, "_catalogue", lambda cohort: ())
    monkeypatch.setattr(r.notices, "_compare_directory", lambda *_, **__: dict(
        receipts=dict(receipts_sha256=r.notices.RECEIPTS), coverage={},
        comparison_sha256=expected, queried=len(records), by_key=records,
    ))
    screened = r.notices.screened(m)
    days = [day-timedelta(days=1), day, following]
    menus = _menus(days, (A,))
    reports, _ = r.projection.project(menus, screened, strict=False)
    augmented, _ = r.annual.prepare(menus, reports)
    series = r._windows(augmented, screened)
    assert series[day].reports[A].year == 2019
    assert series[following].reports[A].year == 2020
    assert series[following].invalidated == ({A: stop} if withdrawn else {})
    assert r._census(series)["potential_events"] == int(not withdrawn)


def _setup(monkeypatch, *, withdrawn=False):
    market = _market((A,), (2019, 2020))
    _changed(market, 2020, adjusted_parent_profit=D(-5))
    if withdrawn:
        event = market.directory[A, 2019]
        market.directory[A, 2019] = replace(event, invalidated=DAY)
    signature = f.issuer.signature(market.directory)
    monkeypatch.setattr(r.notices, "SCREENED_DIRECTORY", signature)
    proof = dict(
        market.proof, directory=dict(selection=signature), screen=dict(r.notices.SCREEN_BINDING),
        values_sha256=f._value_digest(market.originals),
    )
    market = replace(market, proof=proof)
    days = [DAY+timedelta(days=i) for i in range(-5, 5)]
    menus = _menus(days, (A,))
    _, clock = r.projection.project(menus, market)
    reports, projected = r.projection.project(menus, market, strict=False)
    augmented, checked = r.annual.prepare(menus, reports)
    provenance = dict(
        proof, local_clock=clock, reconstructed=projected,
        shortlist_scope_sha256=r.projection.SCOPE, timing="close_after_announcement",
    )
    cfg = r.annual.rules(_rules(menus), checked, provenance)
    return menus, market, augmented, cfg


@pytest.mark.parametrize("withdrawn", [False, True])
def test_first_possible_signal_uses_only_screen_in_force_at_this_close(monkeypatch, withdrawn):
    args = _setup(monkeypatch, withdrawn=withdrawn)
    monkeypatch.setattr(f.store, "control", lambda: pytest.fail("I/O"))
    menus, cfg = r.prepare(*args)
    proof = cfg["disclosures"]["screen_transition"]
    effective = DAY+timedelta(days=1)
    assert proof["potential_events"] == (0 if withdrawn else 1)
    assert menus[DAY].reports[A].year == 2019 and menus[effective].reports[A].year == 2020
    assert proof["placements"] == dict(b_places=10, healthy=6, negative=4)
    assert not menus[DAY].invalidated and not menus[effective+timedelta(days=1)].invalidated
    if withdrawn:
        assert menus[effective].invalidated == {A: DAY}
        assert proof["new_reports"] == dict(withdrawn=1)
    else:
        assert proof["events"][0]["day"] == str(effective)
        assert proof["events"][0]["causes"] == ["nonpositive_adjusted"]
    assert r.digest(r.evidence(menus)) == cfg["disclosures_sha256"]
    assert list(cfg["exits"]) == list(r.NAMES[2:]) and cfg["signal_primary"] == p.PRIMARY
    assert all(cfg["exits"][name]["queue"] == "income" for name in r.NAMES[2:])
    with pytest.raises(TypeError):
        menus[DAY].invalidated[A] = DAY


@pytest.mark.parametrize("bad", ["old", "directory", "clock", "reports", "projection", "proof"])
def test_stale_screen_tampering_or_receipt_time_conflation_rejected(monkeypatch, bad):
    menus, market, enriched, cfg = _setup(monkeypatch)
    provenance = cfg["filing_provenance"]
    if bad == "old":
        del provenance["screen"]
    if bad == "directory":
        provenance["directory"]["selection"] = "a"*64
    if bad == "clock":
        provenance["local_clock"]["documents"] = 1
    if bad == "reports":
        enriched = dict(enriched)
        enriched[DAY] = replace(enriched[DAY], reports={})
    if bad == "projection":
        provenance["reconstructed"]["documents"] += 1
    if bad == "proof":
        _changed(market, 2020, parent_holder_net_profit=D(0))
    with pytest.raises(ValueError):
        r.prepare(menus, market, enriched, cfg)


def _enrich(menus, reports):
    enriched, _ = r.annual.prepare(menus, reports)
    return r._windows(enriched, Row(directory={}))


def test_verified_personal_original_and_all_four_controls_across_seven_periods(monkeypatch):
    h, _, _, original = _fixture(monkeypatch)
    menus = _menus(DAYS)
    original["rules"] = _rules(menus)
    original["continuous"] = _window(r.CONTROL)
    original["windows"] = [_window(r.CONTROL) for _ in range(6)]
    monkeypatch.setattr(base, "PANEL", original["rules"]["panel_sha256"])
    enriched = _enrich(menus, dict.fromkeys(DAYS, {S: _report()}))
    config = r.rules(original["rules"], r.evidence(enriched), _source())
    drift = False

    def run(history, *, names, queues, proof, progress, book_class, extra_stocks):
        assert history is h and names == r.NAMES and queues is r.queues
        assert proof == config and book_class is r.Book and extra_stocks is enriched
        out = dict(
            original, names=names, rules=proof, continuous=_window(names),
            windows=[_window(names) for _ in range(6)],
        )
        if drift:
            row = next(a for a in out["windows"][-1]["accounts"] if a["name"] == "exit_hold")
            row["tax"] = "0.01"
        return out

    monkeypatch.setattr(r.study, "replay", run)
    result = r.personal(h, enriched, config, original)
    assert result["personal_checks"] == base.verify_paths(original, original, r.CONTROL)
    assert result["base_original_sha256"] == base.archives._canonical(original)
    assert result["names"] == list(r.NAMES)
    drift = True
    with pytest.raises(ValueError, match="control mismatch"):
        r.personal(h, enriched, config, original)


def _archive(data, menus):
    cfg = r.rules(_rules(menus), r.evidence(menus), _source())
    data.update(
        version=r.SOURCE, names=list(r.NAMES), plan=r.PLAN, rules=cfg,
        base_original_sha256="9"*64, personal_checks=dict.fromkeys(r.CONTROL, "0"*64),
    )
    for window in (data["continuous"], *data["windows"]):
        copies = [row for row in window["accounts"] if row["name"] == "exit_daily"]
        for name in ("exit_hold", *p.NAMES):
            for row in copies:
                fresh = deepcopy(row)
                fresh["name"] = name
                if "journal" in fresh:
                    if name == "exit_hold":
                        fresh["audit"]["entry_closes"] = fresh["audit"]["decisions"]
                    else:
                        fresh["journal"].update(buy_signals=[], industry_changes=[])
                        fresh["orders_sha256"] = r.digest([])
                window["accounts"].append(fresh)
    return data


def _panel():
    days = [date(2021, 1, 1)+timedelta(days=i) for i in range(1440)]
    menus = _menus(days, drop=True)
    reports = dict.fromkeys(days, {})
    reports[days[0]] = {S: _report(year=2019)}
    return _enrich(menus, reports)


def test_summary_contract_and_rights_accept_only_frozen_seven_arms(monkeypatch):
    source = _data(monkeypatch, ("old", "inc_stocks", "exit_daily"))
    data = _archive(source, _panel())
    for window in (data["continuous"], *data["windows"]):
        for row in window["accounts"]:
            row["equity_sha256"] = r.digest(row["name"])
    assert rights._rules(data) == data["rules"]
    summary = base.report.summarize(data)
    assert summary["primary"] == p.PRIMARY
    for name, control in p.CONTROLS:
        assert control in summary["comparisons"][name]
    data["rules"]["filing_provenance"]["screen"]["changes_sha256"] = "a"*64
    with pytest.raises(ValueError):
        rights._rules(data)


def test_audit_reconciles_both_clocks_and_every_reset_against_screened_provenance(monkeypatch):
    monkeypatch.setattr(base.study.pairs, "OFFSETS", (0,))
    source, _ = _empty_result(monkeypatch)
    menus = _panel()
    data = _archive(source, menus)
    audit = journal.audit(data, menus)
    assert len(audit["windows"]) == 6 and len(audit["groups"]) == 5
    assert audit["groups"][p.PRIMARY][0]["entry_checks"]["eligible"] == 1
    assert not audit["continuous"]["groups"]["exit_hold"]["daily_pairs"]
    assert audit["continuous"]["groups"][p.BOTH]["daily_pairs"] == 4
    data["rules"]["disclosures"]["screen_transition"]["potential_events"] += 1
    with pytest.raises(ValueError):
        journal.audit(data, menus)


def test_rights_twin_reuses_screened_observations_and_reconciles_actual_fees(mini, monkeypatch):
    monkeypatch.setattr(r.study.ranks, "NAMES", miniature.RANK_NAMES)
    days, s = mini.days, mini.s
    q = base.selection
    for day, menu in mini.menus.items():
        mini.data.industries[day][s] = SECTOR
        rows, ranks = mini.h.tape[day]
        mini.h.tape[day] = ([(code, SECTOR, n, z) for code, _, n, z in rows], ranks)
        old = r.study.ranks._stocks(*mini.h.tape[day])["old"]
        queues = dict.fromkeys(q.ARMS, ())
        if day == days[0]:
            queues["income"] = (replace(old[0], source="income"),)
        watch = q.Watch(None, D(1), D(1), 0, 0, None, SECTOR, None, None, None, None, None)
        close = replace(
            menu.close, eligible=1, queues=queues, trends={s: (D(1), D(1))}, watch={s: watch},
        )
        mini.menus[day] = base.Menu(day, old, close, None)
    reports = dict.fromkeys(days, {})
    year = days[0].year-(2 if days[0].month <= 4 else 1)
    reports[days[0]] = {s: _report(s, year=year, day=days[0]-timedelta(days=1))}
    mini.menus.update(_enrich(mini.menus, reports))
    rules = r.rules(_rules(mini.menus), r.evidence(mini.menus), _source())
    opts = dict(names=r.NAMES, book_class=r.Book, candidates=r.queues)
    source = r.encoded(dict(
        mini.original, version=r.SOURCE, plan=r.PLAN, names=r.NAMES, rules=rules,
        continuous=miniature._span(mini, days, **opts),
        windows=[miniature._span(mini, ds, **opts) for ds in (days[:10], days[10:])],
    ))

    def check_short_calendar(result):
        assert result["rules"] == rules and result["names"] == list(r.NAMES)

    monkeypatch.setattr(base.report, "_disclosures", check_short_calendar)
    sidecar = rights.recover(source, mini.h, mini.menus, r.Book, r.queues)
    assert sidecar["counts"]["by_name"] == dict.fromkeys(r.NAMES, 4)
    assert sidecar["completed"] == sidecar["affected"] == 28
    derived = base.rights.apply(source, r.encoded(sidecar))
    for before, after in zip(
        source["continuous"]["accounts"], derived["continuous"]["accounts"], strict=True,
    ):
        if "blocked" in before:
            assert after["declined"] == 1 and D(after["fees"]["commission"]) == 1
            if after["name"] in p.NAMES:
                assert after["journal"]["buy_signals"][0]["report"]["batch_id"] == 101
        else:
            assert before == after
