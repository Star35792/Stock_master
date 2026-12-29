"""Miniature clocks and bank archive binding. Never open a real issuer or trading source."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from scripts.research import (
    bank_stock_journal as journal,
    pure_stock_diagnostics as diagnostics,
    replay_bank_stock as r,
    replay_pure_rights as rights,
)
from tests import test_replay_pure_rights as miniature
from tests.test_bank_stock_policy import BANK, OLD, _report
from tests.test_compare_pure_stock import _data
from tests.test_disclosed_stock_policy import DAY, DAYS, SYMBOLS, S, environment
from tests.test_pure_stock_journal import _empty_result
from tests.test_replay_disclosed_stock import _fixture, _menus, _rules, _window

base, p, q = r.base, r.policy, r.base.selection
case, proofs, mini = miniature.case, miniature.proofs, miniature.study


def _receipts():
    return dict(
        scope_sha256="a"*64, values_sha256="b"*64, receipts_sha256="c"*64,
        research_only=True, pit_verified=False, automatic_promotion=False, ex_post=True,
    )


def _panels(days, symbols=(S,), *, drop=False):
    menus = _menus(days, symbols, drop=drop)
    for i, (day, m) in enumerate(menus.items()):
        industry = OLD if i == 0 else BANK
        queues = {
            k: tuple(replace(pick, industry=industry) for pick in queue)
            for k, queue in m.close.items()
        }
        watch = {s: v._replace(industry=industry) if v else None for s, v in m.close.watch.items()}
        menus[day] = replace(m, close=replace(m.close, queues=queues, watch=watch))
    return menus


def test_verified_both_industry_labels_and_original_order_bound_to_bank_menu():
    first, second = SYMBOLS[:2]
    menus = _panels(DAYS[:3], (first, second))
    day = {first: _report(first, npl_ratio=D(2)), second: _report(second)}
    records = dict.fromkeys(DAYS[:3], day)
    enriched, proof = r.prepare(menus, records)
    assert proof["bank_candidates"] == proof["bank_complete"] == proof["bank_profit"] == 6
    assert proof["bank_by_label"] == {OLD: 2, BANK: 4}
    assert proof["bank_control"]["candidate_places"] == 3
    assert proof["bank_control"]["changed_days"] == 3
    assert enriched[DAY].values() == menus[DAY].values()
    assert enriched[DAY].close is menus[DAY].close
    day.clear()
    assert r.evidence(enriched) == proof
    with pytest.raises(TypeError):
        enriched[DAY].reports[first] = _report()
    config = r.rules(_rules(menus), proof, _receipts())
    assert config["primary"] == p.PRIMARY and config["plan"] == p.PLAN
    assert tuple(config["exits"]) == r.NAMES[2:]
    with pytest.raises(ValueError):
        r.rules(_rules(menus), dict(proof, bank_complete=0), _receipts())
    for flags in (dict(pit_verified=True), dict(ex_post=False), dict(values_sha256="changed")):
        with pytest.raises(ValueError):
            r.rules(_rules(menus), proof, dict(_receipts(), **flags))


def test_no_untracked_unverified_nonpublic_or_older_reports_even_across_gaps():
    menus = _panels(DAYS[:3])
    for changed in (
        {S: _report(day=DAYS[2])}, {S: _report(year=2023)}, {S: _report(batch_id=99)},
        {S: _report(SYMBOLS[1])}, {SYMBOLS[1]: _report(SYMBOLS[1])}, {S: None},
    ):
        with pytest.raises(ValueError):
            r.prepare(menus, {DAY: {S: _report()}, DAYS[1]: {}, DAYS[2]: changed})
    with pytest.raises(ValueError, match="calendar"):
        r.prepare(menus, {})
    with pytest.raises(ValueError, match="untracked"):
        r.prepare(_menus(DAYS[:3], (S,)), dict.fromkeys(DAYS[:3], {S: _report()}))


@pytest.mark.parametrize("name", r.CONTROL)
def test_exact_legacy_control_auctions_and_prefixes_on_actual_books(name):
    batch = environment()
    menus = _panels(DAYS)
    enriched, _ = r.prepare(menus, dict.fromkeys(DAYS, {S: _report()}))
    setup = r.study.ledger.Setup(name, 60, 0, False, False)
    bank = r.Book(setup, batch.funds, trace=True)
    prior = base.Book(setup, batch.funds, trace=True)
    for day in DAYS:
        batch.inputs.industries[day][S] = OLD if day == DAY else BANK
        options = r.queues(None, None, None, enriched[day])
        assert tuple(options) == r.NAMES
        bank.step(batch.day(day), options)
        prior.step(batch.day(day), {name: menus[day]})
        assert bank.rights_prefix() == prior.rights_prefix()
    assert bank.outcome(DAYS) == prior.outcome(DAYS)


def test_replay_verifies_all_control_paths_and_rejects_zero_or_revised_coverage(monkeypatch):
    h, _, _, original = _fixture(monkeypatch)
    menus = _panels(DAYS)
    original["rules"] = _rules(menus)
    enriched, proof = r.prepare(menus, dict.fromkeys(DAYS, {S: _report()}))
    config = r.rules(original["rules"], proof, _receipts())
    failed = False

    def run(history, *, names, queues, proof, progress, book_class, extra_stocks):
        assert history is h and names == r.NAMES and queues is r.queues
        assert proof == config and book_class is r.Book and extra_stocks is enriched
        sample = dict(
            original, names=names, rules=proof, continuous=_window(names),
            windows=[_window(names) for _ in range(6)],
        )
        if failed:
            sample["windows"][-1]["accounts"][0]["tax"] = "99"
        return sample

    monkeypatch.setattr(r.study, "replay", run)
    current = r.personal(h, enriched, config, original)
    assert current["personal_checks"] == base.verify_paths(original, original, r.CONTROL)
    assert current["base_original_sha256"] == base.archives._canonical(original)
    assert len(current["names"]) == 8 and current["version"] == p.VERSION
    failed = True
    with pytest.raises(ValueError, match="control mismatch"):
        r.personal(h, enriched, config, original)
    with pytest.raises(ValueError, match="unmatched"):
        r.personal(h, enriched, dict(config, filing_sha256="a"*64), original)
    empty, proof = r.prepare(menus, dict.fromkeys(DAYS, {}))
    with pytest.raises(ValueError, match="unmeasurable"):
        r.personal(h, empty, r.rules(original["rules"], proof, _receipts()), original)


def _archive(data, panel, proof):
    cfg = r.rules(base.rules(panel, {}), proof, _receipts())
    data.update(
        version=r.SOURCE, names=list(r.NAMES), plan=r.PLAN, rules=cfg,
        base_original_sha256="9"*64, personal_checks=dict.fromkeys(r.CONTROL, "0"*64),
    )
    for w in (data["continuous"], *data["windows"]):
        copies = [v for v in w["accounts"] if v["name"] == "exit_daily"]
        for name in p.NAMES:
            for row in copies:
                fresh = deepcopy(row)
                fresh["name"] = name
                if "journal" in fresh:
                    fresh["journal"].update(buy_signals=[], industry_changes=[])
                    fresh["orders_sha256"] = r.digest([])
                w["accounts"].append(fresh)
    return data


def test_bank_annual_report_comparison_provenance_and_eight_account_audit(monkeypatch):
    monkeypatch.setattr(base.study.pairs, "OFFSETS", (0,))
    source, _ = _empty_result(monkeypatch)
    days = [date(2021, 1, 1)+timedelta(days=i) for i in range(1440)]
    menus = _panels(days, drop=True)
    reports = dict.fromkeys(days, {})
    reports[days[0]] = {S: _report(year=2019)}
    enriched, proof = r.prepare(menus, reports)
    panel = q.evidence(days, {d: m.close for d, m in menus.items()})
    data = _archive(source, panel, proof)
    result = journal.audit(data, enriched)
    assert result["continuous"]["bank_control"]["lists"] == proof["bank_control"]
    assert len(result["windows"]) == 6 and len(result["groups"]) == 6
    assert result["groups"][p.PRIMARY][0]["entry_checks"]["eligible"] == 1
    assert result["continuous"]["groups"][p.PEER]["daily_pairs"] == 4
    data["rules"]["disclosures_sha256"] = "c"*64
    with pytest.raises(ValueError):
        journal.audit(data, enriched)


def test_full_bank_pair_grid_and_diagnostics_preserve_both_controls_and_peers(monkeypatch):
    source = _data(monkeypatch, r.CONTROL)
    menus = _panels(DAYS)
    _, proof = r.prepare(menus, dict.fromkeys(DAYS, {S: _report()}))
    proof["sessions"] = proof["bank_control"]["sessions"] = 1440
    panel = dict(_rules(menus)["panel"], sessions=1440)
    data = _archive(source, panel, proof)
    for w in (data["continuous"], *data["windows"]):
        for row in w["accounts"]:
            row["equity_sha256"] = r.digest(row["name"])
    assert rights._rules(data) == data["rules"]
    summary = base.report.summarize(data)
    assert summary["primary"] == p.PRIMARY
    for name, control in p.CONTROLS:
        assert control in summary["comparisons"][name]
    detail = diagnostics.diagnose(data, p.PRIMARY, ("inc_stocks", p.PEER))
    assert detail["continuous"]["joint"]["common_triple"] == 0
    data["rules"]["exits"][p.PEER]["refill"] = True
    with pytest.raises(ValueError):
        rights._rules(data)


def test_bank_rights_interruption_retains_report_state_and_first_round_fees(mini, monkeypatch):
    """Exercise the real bank book, two fee grids, first blocked open and declining twin."""
    monkeypatch.setattr(r.study.ranks, "NAMES", miniature.RANK_NAMES)
    days, s = mini.days, mini.s
    for day, menu in mini.menus.items():
        mini.data.industries[day][s] = BANK
        rows, ranks = mini.h.tape[day]
        mini.h.tape[day] = ([(code, BANK, n, z) for code, _, n, z in rows], ranks)
        old = r.study.ranks._stocks(*mini.h.tape[day])["old"]
        queues = dict.fromkeys(q.ARMS, ())
        if day == days[0]:
            queues["income"] = (replace(old[0], source="income"),)
        watch = q.Watch(None, D(1), D(1), 0, 0, None, BANK, None, None, None, None, None)
        close = replace(
            menu.close, eligible=1, queues=queues, trends={s: (D(1), D(1))}, watch={s: watch},
        )
        mini.menus[day] = base.Menu(day, old, close, None)
    reports = dict.fromkeys(days, {})
    year = days[0].year - (2 if days[0].month <= 4 else 1)
    reports[days[0]] = {s: _report(s, year=year, day=days[0]-timedelta(days=1))}
    enriched, proof = r.prepare(mini.menus, reports)
    mini.menus.update(enriched)
    panel = q.evidence(days, {d: menu.close for d, menu in mini.menus.items()})
    rules = r.rules(base.rules(panel, {}), proof, _receipts())
    options = dict(names=r.NAMES, book_class=r.Book, candidates=r.queues)
    source = r.encoded(dict(
        mini.original, version=r.SOURCE, plan=r.PLAN, names=r.NAMES, rules=rules,
        continuous=miniature._span(mini, days, **options),
        windows=[miniature._span(mini, ds, **options) for ds in (days[:10], days[10:])],
    ))

    def check_short_calendar(result):
        # The normal comparison requires 1,440 sessions, tested separately above.
        assert result["rules"] == rules
        assert result["names"] == list(r.NAMES)

    monkeypatch.setattr(base.report, "_disclosures", check_short_calendar)
    args = source, mini.h, mini.menus, r.Book, r.queues
    sidecar = rights.recover(*args)
    assert sidecar["counts"]["by_name"] == dict.fromkeys(r.NAMES, 4)
    assert sidecar["completed"] == sidecar["affected"] == 32
    derived = base.rights.apply(source, r.encoded(sidecar))
    for before, after in zip(
        source["continuous"]["accounts"], derived["continuous"]["accounts"], strict=True,
    ):
        if "blocked" in before:
            assert after["declined"] == 1
            assert D(after["fees"]["commission"]) == 1
            if after["name"] in p.NAMES:
                buy, = after["journal"]["buy_signals"]
                assert buy["report"]["batch_id"] == 11
        else:
            assert before == after
    mini.menus[days[0]] = replace(mini.menus[days[0]], reports=mini.menus[days[1]].reports)
    with pytest.raises(ValueError, match="issuer report"):
        rights.recover(*args)
