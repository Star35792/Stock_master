"""Cross-archive non-subscription on synthetic closes, including two issues in one book."""

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_selection_rights as study
from tests.test_mixed_declined_rights import proofs as proof_fixture
from tests.test_mixed_stock_actions import ETF, NONE, UNKNOWN, market
from tests.test_replay_mixed_declined_rights import encoded

proofs = proof_fixture
replay, trial = study.replay, study.trial
first, issuer, digest = replay.first, replay.issuer, replay.digest


def additions(start=11):
    archive = study.extra.ARCHIVE
    stamp = "2024-01-29T00:01:00+00:00"
    receipts = tuple(
        issuer.Receipt(doc.number, i, i+100, doc.packet_sha256, doc.pdf_sha256, stamp, stamp, stamp)
        for i, (_, doc) in enumerate(issuer._documents(archive), start)
    )
    controls = {i.key: issuer._control_hash(i) for i in archive.issues}
    return issuer._market(receipts, controls, archive)


def test_default_ledger_and_both_existing_experiments_still_have_three_issues(proofs):
    more = additions()
    assert len(replay.rights.Ledger(proofs)._ex) == 3
    assert sum(replay.EXPECTED.values()) == 90 and sum(study.prior.EXPECTED.values()) == 359
    assert sum(study.EXPECTED.values()) == 244
    assert not issuer.ACTIONS.keys() & study.extra.ACTIONS.keys()
    with pytest.raises(ValueError, match="all three"):
        replay.rights.Ledger(proofs | more)
    with pytest.raises(ValueError, match="six reviewed"):
        study.Ledger(proofs)
    with pytest.raises(ValueError, match="shared receipts"):
        study.Ledger(proofs | additions(start=6))
    a, b = list(more)[:2]
    with pytest.raises(ValueError, match="misidentified"):
        study.Ledger(proofs | more | {a: more[b]})
    with pytest.raises(ValueError, match="changed rights observation"):
        study.Ledger(proofs | more | {a: replace(more[a], ratio=D(".4"))})


def _selection(h, symbol):
    queue = {d: dict.fromkeys(trial.ARMS, ()) for d in h.days}
    queue[h.days[0]]["rev"] = (first.ranks.Pick(symbol, "bank", D(1), "rev"),)
    proof = dict(
        sessions=len(h.days), version=trial.stock.VERSION, daily=h.days,
        daily_sha256=digest(h.days),
        panel=dict(
            version=trial.stock.panel.VERSION, inputs_sha256=digest(h.proof),
            calendar_sha256=digest(h.days),
        ),
        arms={name: dict(after_sha256=digest([
            (d, digest(trial.stock._projection(queue[d][name]))) for d in h.days
        ])) for name in trial.ARMS},
    )
    return queue, proof


@pytest.fixture
def case(proofs, monkeypatch):
    more = additions()
    observations = sorted((proofs | more).values(), key=lambda p: p.record_date)
    a, b = observations[:2]
    days = [a.record_date-timedelta(days=1)]
    for p in observations:
        days.extend([p.record_date, *p.suspended_days, p.ex_date])
    symbols = (a.symbol, b.symbol)
    halted = {(x.symbol, d) for x in (a, b) for d in x.suspended_days}
    events = {x.ex_date: {x.symbol: replay.rights.stocks.ExDateEvent(
        D(), D(), "unsupported", (x.ratio, x.price),
    )} for x in (a, b)}
    inputs = market(events, days=days, symbols=symbols, halted=halted)
    inputs.industries.update({d: dict.fromkeys(symbols, "bank") for d in days})
    inputs.audit.status_history = {
        s: [(d, "suspended" if (s, d) in halted else "normal") for d in days] for s in symbols
    }
    for bar in inputs.quotes.values():
        bar.low, bar.high = D(8), D(11)
    catalog = Row(admits=lambda *_: True, can_add=lambda *args: args[-1] == "normal")
    policy = Row(
        status=inputs.audit.status, bands={k: ("test", D(11), D(9)) for k in inputs.quotes},
    )
    funds = Row(
        listings={ETF: days[0]}, days=days, events={}, suspended=set(), bars={}, sha256="test",
    )
    tape = {d: ([], dict.fromkeys(first.ranks.STOCKS, ())) for d in days}
    tape[days[0]][0].extend([[s, "bank", 1, "1"] for s in symbols])
    tape[days[0]][1]["old"] = (0, 1)
    h = Row(
        days=days, funds=funds, proof={"funds": funds.sha256}, panel=dict.fromkeys(days, {}),
        tape=tape, verify=lambda: None,
    )
    selected, panel = _selection(h, b.symbol)
    batches = [replay.venue.Batch(
        catalog, inputs, policy, NONE, funds, {}, ds,
        dict(start=ds[0], end=ds[-1], sessions=len(ds), stock_universe="test"), frozenset(halted),
    ) for ds in (days[:4], days[4:13], days[13:])]

    def stream(history, required, *, start, distribution, extra_stocks):
        assert history is h and start == days[0] and distribution == a and extra_stocks is selected
        for i, batch in enumerate(batches):
            if i:
                assert all(s in required() for s in symbols)
            yield batch

    grid = [first.ledger.Setup(name, 60, 0, False, stress)
            for name in ("old", "rev") for stress in (False, True)]
    rows = []
    for cfg in grid:
        p = a if cfg.name == "old" else b
        rows.append(dict(
            **asdict(cfg), first_signal=days[0], completed_closes=days.index(p.ex_date),
            blocked=f"unsupported held action for {p.symbol} on {p.ex_date}",
        ))
    window = dict(
        accounts=rows, start=days[0], end=days[-1], sessions=len(days),
        calendar_sha256=digest(days),
    )
    data = encoded(dict(
        version=trial.FACTORS, plan=trial.PLAN, names=study.NAMES, data=h.proof,
        original_plan=first.PLAN, control_plan=trial.second.PLAN, issuer=asdict(a),
        scale_witness=trial.second.scale_audit.HASH, fill_version=first.orders.VERSION,
        book_version=first.ledger.VERSION, metrics=first.ledger.metrics.VERSION,
        pairs_version=first.pairs.VERSION, intervals=first.pairs.INTERVALS,
        offsets=first.pairs.OFFSETS, capital=first.ledger.INITIAL,
        costs=[m.contract() for m in first.orders.TARIFFS],
        rules=dict(
            plan=trial.PLAN, selected=trial.stock.VERSION, panel=panel, panel_sha256=digest(panel),
            control=trial.BODY, primary="rev", interval=60,
        ),
        continuous=window, windows=[window], batches=[x.proof for x in batches],
    ))
    targets = [dict(window=w, original=r) for w in (0, 1) for r in rows]
    monkeypatch.setattr(study, "TARGETS", digest(targets))
    monkeypatch.setattr(study, "EXPECTED", {(w, s): 2 for w in (0, 1) for s in symbols})
    monkeypatch.setattr(study.breadth, "PANEL", digest(panel))
    monkeypatch.setattr(study.breadth, "BODY", study.prior._canonical(data))
    monkeypatch.setattr(study.breadth, "third_control", lambda: data)
    monkeypatch.setattr(first, "BLOCK", len(days))
    monkeypatch.setattr(first, "verify_plan", lambda: None)
    monkeypatch.setattr(first, "settings", lambda names: grid)
    monkeypatch.setattr(first, "PRICE_PROOF", a.sha256)
    monkeypatch.setattr(first.distribution, "load_distribution", lambda: a)
    monkeypatch.setattr(issuer, "load_rights", lambda: proofs.copy())
    monkeypatch.setattr(study.extra, "load_rights", lambda: more.copy())
    monkeypatch.setattr(replay.venue, "SAMPLE", len(days))
    monkeypatch.setattr(replay.venue, "batches", stream)
    return Row(h=h, selected=selected, panel=panel, data=data, more=more, inputs=inputs, a=a, b=b)


def test_multiple_issues_same_book_originals_unchanged(case):
    before = deepcopy(case.data)
    result = study._run(case.h, case.selected, case.panel)
    assert case.data == before and result["rows_sha256"] == digest(encoded(result["rows"]))
    assert result["completed"] == result["affected"] == 8 and result["changed_blocked"] == 0
    assert result["arms"]["verified_declines"] == 4 and result["controls"]["verified_declines"] == 8
    assert result["declines_by_symbol"] == {case.a.symbol: 4, case.b.symbol: 8}
    assert result["research_only"] and not result["automatic_promotion"]
    for row in result["rows"]:
        old = row["original"]["name"] == "old"
        assert row["ages"] == ([8, 16] if old else [16])
        outcome = row["outcome"]
        assert outcome["declined"] == outcome["trades"] == (2 if old else 1)
        assert all(v["held"] > 0 and v["added"] == v["cash_effect"] == 0
                   for v in row["verified_declines"])
        assert outcome["stock_pnl"] == -outcome["friction"]


def test_other_unsupported_event_remains_a_failure_without_partial_return(case):
    case.inputs.events[case.h.days[-1]] = {case.b.symbol: UNKNOWN}
    result = study._run(case.h, case.selected, case.panel)
    assert result["changed_blocked"] == 8 and result["completed"] == 0
    assert result["verified_declines"] == 12
    assert all("blocked" in r["outcome"] and "stock_pnl" not in r["outcome"]
               for r in result["rows"])


@pytest.mark.parametrize("bad", ["calendar", "units", "control", "panel", "archive", "target"])
def test_changed_inputs_or_evidence_stop_playback(case, bad, monkeypatch):
    if bad == "calendar":
        days = case.h.days.copy()
        days[11], days[12] = days[12], days[11]
        with pytest.raises(ValueError, match="rights span"):
            study._load(days)
        return
    if bad == "units":
        case.inputs.events[case.b.ex_date][case.b.symbol] = UNKNOWN
    if bad == "control":
        case.data["costs"] = []
    if bad == "target":
        monkeypatch.setattr(study, "TARGETS", "different")

    def change(*_):
        if bad == "panel":
            case.selected[case.h.days[0]]["rev"] = ()
        if bad == "archive":
            case.more.clear()

    with pytest.raises(ValueError):
        study._run(case.h, case.selected, case.panel, progress=change)
