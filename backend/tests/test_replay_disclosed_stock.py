"""Synthetic menus, auctions and archive checks. No issuer, raw or market connection."""

import json
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_disclosed_stock as r
from tests.test_disclosed_stock_policy import DAY, SECTOR, SYMBOLS, _report
from tests.test_mixed_cash_account import DAYS, S, environment

q, study, base, d = r.base.selection, r.study, r.base, r.d
SECOND = SYMBOLS[1]


def _menus(days, symbols=(S,), *, drop=False):
    menus = {}
    for i, day in enumerate(days):
        admitted = () if drop and i else symbols
        picks = {key: () for key in q.ARMS}
        for key in ("income", "value"):
            picks[key] = tuple(q.Pick(s, SECTOR, None, key) for s in admitted)
        watch = q.Watch(None, D(10), D(1), 0, 0, 0, SECTOR, 0, 0, None, None, None)
        close = q.Close(
            picks, dict.fromkeys(symbols, (D(1), D(1))),
            {s: watch if s in admitted else None for s in symbols},
            len(admitted), len(admitted), 0, "c"*64,
        )
        previous = None if i < 20 else frozenset(
            p.symbol for p in menus[days[i-20]].close["income"]
        )
        menus[day] = base.Menu(day, (), close, previous)
    return menus


def _rules(menus):
    panel = q.evidence(list(menus), {day: menu.close for day, menu in menus.items()})
    return base.rules(panel, dict.fromkeys(base.CONTROL, "d"*64))


def test_proof_includes_empty_day_every_identity_and_all_comparative_fields_in_stable_order():
    menus = _menus(DAYS[:3], (S, SECOND))
    one, other = _report(), _report(SECOND, batch_id=202, sha256="b"*64, revenue=None)
    rows = {S: one, SECOND: other}
    reports = {DAYS[2]: rows, DAYS[1]: {}, DAY: rows}
    enriched, proof = r.prepare(menus, reports)
    assert proof["sessions"] == 3 and proof["calendar"] == r.digest(DAYS[:3])
    assert proof["observations"] == 4 and proof["symbols"] == proof["documents"] == 2
    assert proof["current_complete"] == 2 and proof["prior_complete"] == 4
    assert proof["ordinary_complete"] == {"income": 2, "value": 2}
    assert proof["industry_control"]["nonempty_days"] == 2
    assert proof["industry_control"]["changed_days"] == 0
    assert enriched[DAY].close is menus[DAY].close and enriched[DAY].reports[S] is one
    assert enriched[DAY].values() == menus[DAY].values()
    assert r.prepare(menus, {
        day: dict(reversed(list(items.items()))) for day, items in reversed(list(reports.items()))
    })[1] == proof
    assert json.loads(json.dumps(proof)) == proof
    modified = replace(one, prior={2023: {d.PARENT: D(500)}})
    rows[S] = modified
    changed = r.prepare(menus, reports)[1]
    assert changed["documents_sha256"] != proof["documents_sha256"]
    assert changed["observations_sha256"] != proof["observations_sha256"]
    shifted = r.prepare(menus, {DAY: rows, DAYS[1]: rows, DAYS[2]: {}})[1]
    assert changed["documents_sha256"] == shifted["documents_sha256"]
    assert changed["observations_sha256"] != shifted["observations_sha256"]
    assert r.evidence(enriched) == proof
    with pytest.raises(TypeError):
        enriched[DAY].reports[S] = modified
    with pytest.raises(TypeError):
        enriched[DAY] = enriched[DAYS[1]]


@pytest.mark.parametrize("items", [
    {}, {DAY: None}, {DAY: {S: None}}, {DAY: {SECOND: _report(SECOND)}},
    {DAY: {S: _report(SECOND)}}, {DAY: {S: _report(day=DAY)}},
    {DAY: {S: _report(day=DAYS[1])}}, {DAY: {S: _report(year=2022)}},
    {DAY: {S: _report().evidence()}}, {DAY: {}, DAYS[1]: {}},
])
def test_reject_unobserved_dates_wrong_identity_untracked_and_nonpublic_reports(items):
    with pytest.raises(ValueError):
        r.prepare(_menus([DAY]), items)


def test_reject_stale_versions_across_gaps_and_ambiguous_versions_before_decision():
    menus = _menus(DAYS[:3])
    with pytest.raises(ValueError, match="conflicting"):
        r.prepare(menus, {DAY: {S: _report()}, DAYS[1]: {}, DAYS[2]: {S: _report(batch_id=42)}})
    for older in (_report(year=2023), _report(day=date(2025, 2, 1))):
        with pytest.raises(ValueError, match="reverted"):
            r.prepare(menus, {DAY: {S: _report()}, DAYS[1]: {}, DAYS[2]: {S: older}})
    with pytest.raises(ValueError, match="calendar"):
        r.prepare(dict(reversed(list(menus.items()))), dict.fromkeys(menus, {}))
    with pytest.raises(ValueError, match="misaligned"):
        r.prepare({DAY: menus[DAYS[1]]}, {DAY: {}})


def test_bound_contract_retains_old_panel_and_excludes_unrelated_exit_policies():
    menus = _menus([DAY])
    _, proof = r.prepare(menus, {DAY: {S: _report()}})
    original, provenance = _rules(menus), {"files": ["a"*64]}
    snapshot = r.encoded(original)
    cfg = r.rules(original, proof, provenance)
    assert original == snapshot and cfg["panel"] == original["panel"]
    assert cfg["plan"] == r.PLAN == d.PLAN and r.SOURCE == d.VERSION
    assert cfg["primary"] == cfg["signal_primary"] == d.PRIMARY
    assert tuple(cfg["exits"]) == r.NAMES[2:] and len(r.NAMES) == 19
    assert cfg["industry_plan"] == d.INDUSTRY_PLAN
    assert cfg["exits"]["exit_daily"] == original["exits"]["exit_daily"]
    assert cfg["exits"][d.PRIMARY] == d.contract()[d.PRIMARY]
    assert cfg["base_rules_sha256"] == r.digest(snapshot)
    assert cfg["base_plan"] == snapshot["plan"]
    assert cfg["signals"] == snapshot["signals"] and cfg["interval"] == 60
    assert cfg["disclosures_sha256"] == r.digest(proof)
    assert cfg["filing_sha256"] == r.digest(provenance)
    for bad in (
        dict(proof, calendar=""), dict(proof, pit_verified=True), dict(proof, sessions=2),
        dict(proof, industry_control=dict(proof["industry_control"], changed_days=2)),
    ):
        with pytest.raises(ValueError):
            r.rules(original, bad, provenance)
    with pytest.raises(ValueError):
        r.rules(dict(original, tariff="legacy"), proof, provenance)
    with pytest.raises(ValueError):
        r.rules(original, proof, {})
    provenance["files"].clear()
    original["panel"].clear()
    proof.clear()
    assert cfg["filing_provenance"]["files"] and cfg["disclosures"] and cfg["panel"]


@pytest.mark.parametrize("name", r.NAMES)
def test_actual_ledger_auctions_tax_signal_and_rights_prefix_preserve_four_controls(name):
    batch = environment()
    for day in DAYS:
        batch.inputs.industries[day][S] = SECTOR
    menus = _menus(DAYS, drop=True)
    fresh = _report()
    correction = _report(
        day=DAYS[5], batch_id=502, sha256="b"*64, act_cash_flow_net=D(-1),
    )
    enriched, _ = r.prepare(menus, {
        day: {S: fresh if day <= DAYS[5] else correction} for day in DAYS
    })
    setup = study.ledger.Setup(name, 60, 0, False, False)
    book = r.Book(setup, batch.funds, trace=True)
    original = base.Book(setup, batch.funds, trace=True) if name in r.CONTROL else None
    for i, day in enumerate(DAYS):
        market = batch.day(day)
        extra = study._eligible(market, enriched[day])
        candidates = r.queues(None, None, None, extra)
        assert tuple(candidates) == r.NAMES and candidates[name] is extra
        book.step(market, candidates)
        prefix = book.rights_prefix()
        if original:
            original.step(market, {name: menus[day]})
            assert prefix == original.rights_prefix()
        elif i == 0:
            assert prefix["buy_signals"][0]["status"] == "pending"
            item = prefix["pending_reports"][S]
            assert item == (None if book.active.minimum == 0 else fresh.evidence())
        elif i == 1 and book.active.sell == "deterioration":
            assert prefix["held_reports"][S] == fresh.evidence()
    result = book.outcome(DAYS)
    if original:
        assert result == original.outcome(DAYS)
        return
    journal = result["journal"]
    assert result["stock_gross"] > 0 and result["fees"]["commission"] == result["trades"]
    assert journal["buy_signals"][0]["status"] == "filled"
    if book.active.sell == "deterioration":
        assert book.fills[-1][0:2] == (DAYS[6], DAYS[7])
        assert result["trades"] == 2 and result["tax"] > 0
        assert journal["exits"][0]["evidence"]["report"] == correction.evidence()
    else:
        assert result["trades"] == 1 and S in book.holdings and not journal["exits"]


def _window(names):
    accounts = []
    for setup in study.settings(names):
        row = asdict(setup)
        if setup.offset == 57:
            row.update(blocked="rights", completed_closes=60)
        else:
            row.update(tax="1.20", trace={"holdings": {}}, journal={"exits": []})
        accounts.append(row)
    return dict(
        sessions=240, start="2025-04-01", end="2025-11-30",
        calendar_sha256="9"*64, accounts=accounts,
    )


def _fixture(monkeypatch, *, empty=False):
    menus = _menus(DAYS)
    h = Row(
        days=DAYS, proof={"prices": "fixture"},
        tape=dict.fromkeys(DAYS, ((), dict.fromkeys(study.ranks.STOCKS, ()))),
    )
    monkeypatch.setattr(base.report.panel, "INPUT_SHA", r.digest(h.proof))
    original = dict(
        version=base.report.SOURCE, plan=base.report.PLAN, automatic_promotion=False,
        rules=_rules(menus), data=h.proof, issuer={"sha256": study.PRICE_PROOF},
        capital="50000", fill_version=base.orders.VERSION, book_version=study.ledger.VERSION,
        costs=r.encoded([model.contract() for model in base.orders.HUAXIN]),
        names=list(base.NAMES), metrics=study.ledger.metrics.VERSION,
        pairs_version=study.pairs.VERSION, intervals=[20, 60], offsets=list(study.pairs.OFFSETS),
        continuous=_window(r.CONTROL), windows=[_window(r.CONTROL) for _ in range(6)],
    )
    enriched, proof = r.prepare(menus, dict.fromkeys(DAYS, {} if empty else {S: _report()}))
    config = r.rules(original["rules"], proof, dict(
        batch_digest="a"*64, screen=dict(r.notices.SCREEN_BINDING),
    ))
    return h, enriched, config, original


def test_personal_routes_and_normalizes_all_accounts_preserving_control_evidence(monkeypatch):
    h, menus, config, original = _fixture(monkeypatch)
    progress = []

    def replay(history, *, names, queues, proof, progress, book_class, extra_stocks):
        assert history is h and names == r.NAMES and queues is r.queues
        assert extra_stocks is menus and proof == config and book_class is r.Book
        progress(1)
        return dict(
            original, names=names, rules=proof, continuous=_window(names),
            windows=[_window(names) for _ in range(6)], batches=[{"day": DAY, "cash": D("1.70")}],
        )

    monkeypatch.setattr(study, "replay", replay)
    result = r.personal(h, menus, config, original, progress=progress.append)
    assert progress == [1] and result["names"] == list(r.NAMES)
    assert result["base_original_sha256"] == base.archives._canonical(original)
    assert result["personal_checks"] == base.verify_paths(original, original, r.CONTROL)
    assert result["version"] == d.VERSION and result["plan"] == d.PLAN
    assert result["batches"] == [{"day": DAY.isoformat(), "cash": "1.70"}]
    assert result["automatic_promotion"] is False
    for name, field in zip(r.CONTROL, ("tax", "trace", "blocked", "journal"), strict=True):
        row = next(
            v for v in result["windows"][-1]["accounts"] if v["name"] == name and field in v
        )
        old, row[field] = row[field], "changed"
        with pytest.raises(ValueError, match=f"control mismatch {name}"):
            r._verify(result, original)
        row[field] = old
    with pytest.raises(ValueError, match="input costs"):
        r._verify(dict(result, costs=[]), original)
    result["windows"][-1]["calendar_sha256"] = "e"*64
    with pytest.raises(ValueError, match="calendar"):
        r._verify(result, original)


def test_personal_rejects_changed_rules_history_or_unmeasurable_filing_before_replay(monkeypatch):
    monkeypatch.setattr(study, "replay", lambda *a, **kw: pytest.fail("must not run"))
    h, menus, config, original = _fixture(monkeypatch)
    for key in ("disclosures_sha256", "filing_sha256", "base_rules_sha256", "primary"):
        with pytest.raises(ValueError, match="unmatched"):
            r.personal(h, menus, dict(config, **{key: "changed"}), original)
    changed = dict(menus)
    changed[DAY] = replace(menus[DAY], old=menus[DAY].close["value"])
    with pytest.raises(ValueError, match="misaligned"):
        r.personal(h, changed, config, original)
    h.proof = {"prices": "changed"}
    with pytest.raises(ValueError, match="different"):
        r.personal(h, menus, config, original)
    with pytest.raises(ValueError, match="no usable"):
        r.personal(*_fixture(monkeypatch, empty=True))
