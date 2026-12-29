"""Synthetic end-to-end entry grid, screened provenance and declined-rights twins."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from scripts.research import (
    pure_entry_journal as journal,
    replay_pure_entry as r,
    replay_pure_rights as rights,
)
from tests import test_replay_pure_rights as miniature
from tests.test_annual_peer_selection import BANK, DAY, A, B, _market
from tests.test_bank_stock_policy import _report as bank_report
from tests.test_compare_pure_stock import _data
from tests.test_disclosed_stock_policy import DAYS, SECTOR, S, _report
from tests.test_pure_entry_counterfactual import _clock, _fixture as prior
from tests.test_pure_entry_portfolio import _run
from tests.test_pure_stock_journal import _empty_result
from tests.test_replay_disclosed_stock import _fixture, _menus, _rules, _window

p, base, q = r.policy, r.base, r.base.selection
case, proofs, mini = miniature.case, miniature.proofs, miniature.study


def _sources():
    return dict(_clock(), bank=_clock(bank=True))


def _augment(menus, reports, breports=None):
    ordinary, _ = r.annual.prepare(menus, reports)
    banks, _ = r.banks.prepare(menus, breports or dict.fromkeys(menus, {}))
    schedule = r.timing._schedule(list(menus), dict(ordinary=ordinary, bank=banks))
    return r._menus(menus, ordinary, banks, schedule["events"])


def test_authenticated_two_sources_global_dedup_and_no_future_signal_in_book(monkeypatch):
    _, menus, ordinary, bank, *_ = prior(monkeypatch)
    original = _rules(menus)
    sources = _sources()
    bank_source = sources.pop("bank")
    cfg = r.annual.rules(original, r.annual.evidence(ordinary), sources)
    bcfg = r.banks.rules(original, r.banks.evidence(bank), bank_source)
    expected = r.timing.schedule(menus, ordinary, bank, cfg, bcfg)
    augmented, result = r.prepare(menus, ordinary, bank, cfg, bcfg)
    arrivals = result["disclosures"]["arrivals"]
    assert arrivals["events_sha256"] == expected["events_sha256"]
    assert arrivals["count"] == 1 and result["signal_primary"] == p.PRIMARY
    assert result["ordinary_rules_sha256"] == r.digest(cfg)
    assert result["bank_rules_sha256"] == r.digest(bcfg)
    event, = augmented[next(iter(menus))].arrivals
    assert set(event.details) == set(r.KNOWN)
    assert not {"through", "upper"}.intersection(event.details)
    with pytest.raises(TypeError):
        event.details["rank"] = 13
    cfg["filing_provenance"].pop("screen")
    with pytest.raises(ValueError, match="screen"):
        r.prepare(menus, ordinary, bank, cfg, bcfg)


def test_wrong_directory_cannot_be_resigned_by_recomputing_ordinary_rules(monkeypatch):
    _, menus, ordinary, bank, cfg, bcfg = prior(monkeypatch)
    fields = deepcopy(cfg["filing_provenance"])
    fields["directory"]["selection"] = "a"*64
    changed = r.annual.rules(_rules(menus), r.annual.evidence(ordinary), fields)
    for fn in (r.timing.schedule, r.prepare):
        with pytest.raises(ValueError, match="screen"):
            fn(menus, ordinary, bank, changed, bcfg)


def test_matching_event_hash_never_substitutes_for_full_receipts_and_first_decision(monkeypatch):
    args = prior(monkeypatch)
    raw = r.timing.diagnose(*args)
    menus, cfg = r.prepare(*args[1:])
    result = dict(
        rules=cfg, data=args[0].proof, costs=raw["tariffs"], book_version=r.study.ledger.VERSION,
        fill_version=base.orders.VERSION, issuer=dict(sha256=r.study.PRICE_PROOF),
    )
    proof = cfg["disclosures"]["arrivals"]

    def check(archive):
        return journal._witness(archive, proof, result=result, menus=menus)

    assert len(check(raw)) == 1
    with pytest.raises(ValueError, match="trusted"):
        journal._witness(raw, proof)
    for key, value in (
        ("market_sha256", "0"*64), ("issuer_sha256", "1"*64), ("book_version", "wrong"),
        ("fill_version", "changed"), ("tariffs", []), ("capital", "999"), ("wait", 19),
    ):
        with pytest.raises(ValueError, match="single-seat"):
            check(dict(raw, **{key: value}))
    for arm in ("ordinary", "bank"):
        changed = deepcopy(raw)
        changed["sources"][arm]["rules_sha256"] = "a"*64
        with pytest.raises(ValueError, match="single-seat"):
            check(changed)
    for key, value in (
        ("index", 99), ("index", 2), ("day", "2023-03-17"), ("status", "action"),
        ("status", "unavailable"), ("rank", 2),
    ):
        altered = deepcopy(raw)
        altered["records"][0]["decision"][key] = value
        altered["records_sha256"] = r.digest(altered["records"])
        with pytest.raises(ValueError, match="single-seat"):
            check(altered)
    changed = deepcopy(raw)
    changed["records"][0]["actions"] = [[str(list(menus)[1]), "cash_dividend"]]
    changed["records_sha256"] = r.digest(changed["records"])
    with pytest.raises(ValueError, match="single-seat"):
        check(changed)


def test_rank_code_priority_when_bank_and_ordinary_arrive_together():
    days = [DAY+timedelta(days=i) for i in range(61)]
    base_menus = _menus(days, (A, B))
    for menu in base_menus.values():
        menu.close.queues["income"] = (q.Pick(B, BANK, None, "income"),)
        menu.close.queues["value"] = (q.Pick(A, SECTOR, None, "value"),)
        for s in (A, B):
            w = menu.close.watch[s]
            menu.close.watch[s] = w._replace(
                industry=BANK if s == B else SECTOR,
                annual_cash=(D(1),)*3, conservative=F(1, 10), peer_yield=F(1, 20),
            )
    menus = _augment(
        base_menus, dict.fromkeys(days, {A: _report(A)}), dict.fromkeys(days, {B: bank_report(B)}),
    )
    batch = _market(days)
    batch.inputs.events.clear()
    book = r.Book(r.study.ledger.Setup(p.NOW, 60, 0, False, False), batch.funds, trace=True)
    for day in days:
        batch.inputs.industries[day][B] = BANK
        book.step(batch.day(day), r.queues(None, None, None, menus[day]))
    row = r.encoded(book.outcome(days))
    buys = row["journal"]["buy_signals"]
    assert [(b["rank"], b["candidate_rank"], b["symbol"]) for b in buys] == [(1, 1, A), (2, 1, B)]
    journal._account(row, journal._Period(days, menus))


def test_single_seat_action_witness_and_unsupported_veto_cannot_change_a_decision():
    row, period = _run(action=2)
    obs = period.menus
    menus = {m.day: m for m in obs}
    events = [dict(period.events[0, B].details, through=str(obs[-1].day))]
    key = str(obs[2].day)
    kind = row["journal"]["decisions"][0][-1]
    records = [dict(
        event_index=0, actions=[[key, kind]],
        decision=dict(index=2, day=key, kind=kind, status="action"),
    )]
    source = dict(
        plan=r.timing.PLAN, version=r.timing.VERSION, records=records, events=events,
        events_sha256=r.digest(events), records_sha256=r.digest(records),
        research_only=True, pit_verified=False,
    )
    period.witness = journal._decisions(source, menus)
    journal._account(row, period)
    altered = deepcopy(row)
    altered["journal"]["decisions"][0][-1] = "changed"
    with pytest.raises(ValueError, match="action"):
        journal._account(altered, period)
    records.clear()
    with pytest.raises(ValueError):
        journal._decisions(source, menus)


def test_personal_grid_requires_exact_control_fields_and_rules(monkeypatch):
    h, _, _, original = _fixture(monkeypatch)
    menus = _menus(DAYS)
    original["rules"] = _rules(menus)
    original["continuous"] = _window(r.CONTROL)
    original["windows"] = [_window(r.CONTROL) for _ in range(6)]
    monkeypatch.setattr(base, "PANEL", original["rules"]["panel_sha256"])
    enriched = _augment(menus, dict.fromkeys(DAYS, {S: _report()}))
    config = r.rules(original["rules"], r.evidence(enriched), _sources())
    drift = False

    def run(history, *, names, queues, proof, progress, book_class, extra_stocks):
        assert history is h and names == r.NAMES and queues is r.queues
        assert proof == config and book_class is r.Book and extra_stocks is enriched
        out = dict(
            original, names=names, rules=proof, continuous=_window(names),
            windows=[_window(names) for _ in range(6)],
        )
        if drift:
            out["windows"][-1]["accounts"][0]["tax"] = "123"
        return out

    monkeypatch.setattr(r.study, "replay", run)
    result = r.personal(h, enriched, config, original)
    assert result["personal_checks"] == base.verify_paths(original, original, r.CONTROL)
    assert result["base_original_sha256"] == base.archives._canonical(original)
    assert result["names"] == list(r.NAMES)
    drift = True
    with pytest.raises(ValueError, match="control mismatch"):
        r.personal(h, enriched, config, original)


def _archive(data):
    days = [date(2021, 1, 1)+timedelta(days=i) for i in range(1440)]
    menus = _menus(days, drop=True)
    reports = dict.fromkeys(days, {})
    reports[days[0]] = {S: _report(year=2019)}
    menus = _augment(menus, reports)
    cfg = r.rules(_rules(menus), r.evidence(menus), _sources())
    data.update(
        version=r.SOURCE, names=list(r.NAMES), plan=r.PLAN, rules=cfg,
        base_original_sha256="a"*64, personal_checks=dict.fromkeys(r.CONTROL, "e"*64),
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
                        fresh["journal"].update(
                            buy_signals=[], decisions=[], inventory={}, observing=[],
                        )
                        fresh["orders_sha256"] = r.digest([])
                window["accounts"].append(fresh)
    return data, menus


def test_summary_and_new_entry_eligibility_under_all_cost_and_reference_pairs(monkeypatch):
    data, _ = _archive(_data(monkeypatch, ("old", "inc_stocks", "exit_daily")))
    for window in (data["continuous"], *data["windows"]):
        for row in window["accounts"]:
            row["equity_sha256"] = r.digest(row["name"])
    assert rights._rules(data) == data["rules"]
    summary = base.report.summarize(data)
    assert summary["primary"] == p.PRIMARY
    for name, control in p.CONTROLS:
        assert control in summary["comparisons"][name]
    data["rules"]["filing_provenance"]["bank"]["industry_audit"]["unclassified"] += 1
    with pytest.raises(ValueError):
        rights._rules(data)


def test_seven_window_audit_includes_all_idle_accounts_but_not_enough_offsets(monkeypatch):
    monkeypatch.setattr(base.study.pairs, "OFFSETS", (0,))
    source, _ = _empty_result(monkeypatch)
    data, menus = _archive(source)
    audit = journal.audit(data, menus)
    assert len(audit["windows"]) == 6 and len(audit["groups"]) == 5
    assert audit["continuous"]["joint"]["count"] == 1
    assert audit["continuous"]["joint"]["by_case"]["strict_base"][p.NOW]["median_net"] == 0
    assert audit["resets"]["status"] == "insufficient"
    assert audit["continuous"]["groups"][p.PRIMARY]["daily_pairs"] == 4
    data["rules"]["disclosures"]["arrivals"]["wait"] = 19
    with pytest.raises(ValueError):
        journal.audit(data, menus)


def test_actual_declined_rights_twin_for_immediate_filled_and_pending_watches(mini, monkeypatch):
    monkeypatch.setattr(r.study.ranks, "NAMES", miniature.RANK_NAMES)
    days, s = mini.days, mini.s
    for day, menu in mini.menus.items():
        mini.data.industries[day][s] = SECTOR
        rows, ranks = mini.h.tape[day]
        mini.h.tape[day] = ([(code, SECTOR, n, z) for code, _, n, z in rows], ranks)
        old = r.study.ranks._stocks(*mini.h.tape[day])["old"]
        queues = dict.fromkeys(q.ARMS, ())
        if day == days[0]:
            for queue in ("income", "value"):
                queues[queue] = (replace(old[0], source=queue),)
        watch = q.Watch(
            None, D(1), D(1), 0, 0, None, SECTOR, None, None, (D(1),)*3, F(1, 10), F(1, 20),
        )
        close = replace(
            menu.close, eligible=1, queues=queues, trends={s: (D(1), D(1))}, watch={s: watch},
        )
        mini.menus[day] = base.Menu(day, old, close, None)
    reports = dict.fromkeys(days, {})
    year = days[0].year-(2 if days[0].month <= 4 else 1)
    reports[days[0]] = {s: _report(s, year=year, day=days[0]-timedelta(days=1))}
    mini.menus.update(_augment(mini.menus, reports))
    rules = r.rules(_rules(mini.menus), r.evidence(mini.menus), _sources())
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
    assert sidecar["completed"] == sidecar["affected"] > 0
    derived = base.rights.apply(source, r.encoded(sidecar))
    assert p.NOW in sidecar["counts"]["by_name"]
    for before, after in zip(
        source["continuous"]["accounts"], derived["continuous"]["accounts"], strict=True,
    ):
        if "blocked" in before:
            assert after["declined"] == 1 and D(after["fees"]["commission"]) == 1
            if after["name"] == p.NOW:
                assert after["journal"]["buy_signals"][0]["report"]["batch_id"] == 101
        else:
            assert before == after
