"""Isolated playback on a miniature frozen market with the actual account and fee models."""

import json
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_declined_rights as replay
from tests.test_mixed_declined_rights import proofs as proof_fixture
from tests.test_mixed_stock_actions import ETF, NONE, UNKNOWN, market

first = replay.first
proofs = proof_fixture


def encoded(value):
    return json.loads(json.dumps(value, default=str))


def grid():
    return [first.ledger.Setup("old", 20, i, supplement, stress)
            for i in (0, 3) for supplement in (False, True) for stress in (False, True)]


def window(ds, p):
    records = []
    for setup in grid():
        row = dict(**asdict(setup), first_signal=str(ds[setup.offset]))
        if p.ex_date in ds and not setup.offset and not setup.supplemental:
            row.update(
                blocked=f"unsupported held action for {p.symbol} on {p.ex_date}",
                completed_closes=ds.index(p.ex_date),
            )
        records.append(row)
    return dict(
        accounts=records, calendar_sha256=replay.digest(ds), sessions=len(ds),
        start=str(ds[0]), end=str(ds[-1]),
    )


@pytest.fixture
def case(proofs, monkeypatch):
    p = next(iter(proofs.values()))
    s, end = p.symbol, p.ex_date
    days = [
        p.record_date-timedelta(days=1), p.record_date, *p.suspended_days, end,
        *(end+timedelta(days=i) for i in range(1, 12)),
    ]
    event = replay.rights.stocks.ExDateEvent(D(), D(), "unsupported", (p.ratio, p.price))
    data = market(
        {end: {s: event}}, days=days, symbols=(s,), halted={(s, d) for d in p.suspended_days},
    )
    data.audit.status_history = {s: [
        (d, "suspended" if d in p.suspended_days else "normal") for d in days
    ]}
    data.industries.update({d: {s: "bank"} for d in days})
    for bar in data.quotes.values():
        bar.low, bar.high = D(8), D(11)
    data.quotes[s, end].close = D(9)
    catalog = Row(admits=lambda *_: True, can_add=lambda *args: args[-1] == "normal")
    policy = Row(
        status=data.audit.status, bands={k: ("test", D(11), D(9)) for k in data.quotes},
    )
    funds = Row(
        listings={ETF: days[0]}, days=days, events={}, suspended=set(), bars={}, sha256="funds",
    )
    batches = []
    for i, ds in enumerate((days[:4], days[4:13], days[13:])):
        proof = dict(start=ds[0], end=ds[-1], sessions=len(ds), stock_universe=str(i))
        batches.append(replay.venue.Batch(
            catalog, data, policy, NONE, funds, {}, ds, proof, frozenset(data.suspended_days),
        ))
    calls, carried = [], []

    def source(h, required, *, start, distribution):
        assert h.funds == funds and start == days[0] and distribution == p
        for b in batches:
            carried.append(required())
            yield b

    history = Row(
        days=days, funds=funds, tape=dict.fromkeys(days, ([], {})), panel=dict.fromkeys(days, {}),
        verify=lambda: calls.append("verified"), proof=dict(funds=funds.sha256),
    )
    pick = first.orders.rank.Pick(s, "bank", D(1), "old")
    monkeypatch.setattr(first.ranks, "NAMES", ("old",))
    monkeypatch.setattr(first.ranks, "queues", lambda *_: dict(old=[pick]))
    monkeypatch.setattr(first, "settings", lambda names: grid())
    monkeypatch.setattr(first, "verify_plan", lambda: None)
    monkeypatch.setattr(first, "BLOCK", 10)
    monkeypatch.setattr(first, "PRICE_PROOF", p.sha256)
    monkeypatch.setattr(first.distribution, "load_distribution", lambda: p)
    monkeypatch.setattr(replay.issuer, "load_rights", lambda: proofs.copy())
    monkeypatch.setattr(replay.venue, "SAMPLE", len(days))
    monkeypatch.setattr(replay.venue, "batches", source)
    monkeypatch.setattr(replay, "EXPECTED", {(0, s): 2, (1, s): 2})
    monkeypatch.setattr(replay.archive, "_source", lambda data: calls.append("source"))
    result = encoded(dict(
        version=first.VERSION, plan=first.PLAN, data=history.proof, issuer=asdict(p),
        fill_version=first.orders.VERSION, book_version=first.ledger.VERSION,
        metrics=first.ledger.metrics.VERSION, pairs_version=first.pairs.VERSION,
        rules=dict(plan=first.PLAN, rank=first.ranks.VERSION), names=first.ranks.NAMES,
        intervals=first.pairs.INTERVALS, offsets=first.pairs.OFFSETS,
        capital=first.ledger.INITIAL, costs=[m.contract() for m in first.orders.TARIFFS],
        continuous=window(days, p), windows=[window(days[:10], p), window(days[10:], p)],
        batches=[b.proof for b in batches],
    ))
    result["batches"][1]["stock_universe"] = "different carry"
    return Row(
        result=result, h=history, batches=batches, calls=calls, carried=carried, data=data,
        p=p, days=days, s=s,
    )


def test_complete_prefix_and_independent_resets_for_both_fees(case):
    original = deepcopy(case.result)
    progress = []
    result = replay.run(case.result, case.h, progress=lambda *x: progress.append(x))
    assert case.result == original and case.calls == ["source", "verified", "verified", "source"]
    assert case.carried == [set(), {case.s}, {case.s}]
    assert [n for n, *_ in progress] == [4, 13, 20]
    assert result["batches_sha256"] != result["prior_batches_sha256"]
    assert result["completed"] == result["affected"] == 4 and not result["changed_blocked"]
    rows = result["rows"]
    assert [r["window"] for r in rows] == [0, 0, 1, 1]
    assert result["rows_sha256"] == replay.digest(encoded(rows))
    for i, r in enumerate(rows):
        assert r["prefix_sha256"] == rows[i % 2]["prefix_sha256"]
        assert r["ages"] == [r["original"]["completed_closes"]] == [8]
        note, = r["verified_declines"]
        assert note["symbol"] == case.s and note["day"] == case.p.ex_date
        outcome = r["outcome"]
        assert outcome["first_signal"] == case.days[0]
        assert outcome["stress"] == bool(i % 2)
        assert outcome["declined"] == outcome["trades"] == 1
        assert not outcome["supplemental"] and "trace" not in outcome
    assert rows[0]["outcome"]["friction"] < rows[1]["outcome"]["friction"]
    assert rows[0]["outcome"]["equity_sha256"] != rows[2]["outcome"]["equity_sha256"]


def test_new_blockage_does_not_hide_decline_or_supply_partial_return(case):
    case.data.events[case.days[11]] = {case.s: UNKNOWN}
    result = replay.run(case.result, case.h)
    assert result["completed"] == result["changed_blocked"] == 2
    assert case.carried[-1] == set()
    for row in result["rows"][:2]:
        new = row["outcome"]
        assert new["blocked"] != row["original"]["blocked"]
        assert new["completed_closes"] == 11 and "total" not in new
        assert row["ages"] == [8] and len(row["verified_declines"]) == 1


@pytest.mark.parametrize("bad", [
    "age", "offset", "first", "supplement", "unrelated", "calendar", "dropped",
])
def test_misidentified_original_paths_stop_before_replay(case, bad):
    base = case.result["continuous"]
    row = base["accounts"][0]
    if bad == "age":
        row["completed_closes"] -= 1
    elif bad == "offset":
        row["offset"] = 3
    elif bad == "first":
        row["first_signal"] = case.days[2].isoformat()
    elif bad == "supplement":
        row["supplemental"] = True
    elif bad == "unrelated":
        row["blocked"] = "unsupported held action for a different stock"
    elif bad == "calendar":
        base["calendar_sha256"] = "changed"
    else:
        base["accounts"].pop()
    with pytest.raises(ValueError):
        replay.run(case.result, case.h)
    assert not case.carried


@pytest.mark.parametrize("bad", ["rate", "evidence", "first", "clock", "same", "short"])
def test_contract_or_batch_drift_is_rejected(case, bad, monkeypatch):
    if bad == "rate":
        case.result["costs"][1]["impact_bps"] = "15"
    elif bad == "evidence":
        original = replay.issuer.load_rights()
        reads = iter([original, {}])
        monkeypatch.setattr(replay.issuer, "load_rights", lambda: next(reads))
    elif bad == "first":
        case.result["batches"][0]["stock_universe"] = "changed"
    elif bad == "clock":
        case.result["batches"][1]["start"] = "2020-01-01"
    elif bad == "same":
        case.result["batches"][2]["added"] = True
    else:
        case.batches.pop()
    with pytest.raises(ValueError):
        replay.run(case.result, case.h)


def test_shifted_ledger_or_strict_reason_cannot_extend_a_path(case):
    args = replay._targets(case.result, case.days)[0][0]
    for change in ("cash", "block", "earlier"):
        path = replay._Path(case.h, replay.issuer.load_rights(), *args)
        pre = [d for d in case.days if d < case.p.ex_date]
        for d in pre:
            path.step(case.batches[0].day(d), first.ranks.queues())
        if change == "cash":
            path.book.cash += D(".01")
        elif change == "block":
            path.original["blocked"] = "other failure"
        else:
            path.control.failure = "other failure"
        with pytest.raises(ValueError):
            path.step(case.batches[0].day(case.p.ex_date), first.ranks.queues())


def test_unverified_source_cannot_open_a_market():
    with pytest.raises(ValueError, match="unverified first"):
        replay.run({"version": "unknown"})


def test_prefix_copies_registered_units_and_payment_lists_without_sharing(case):
    args = replay._targets(case.result, case.days)[0][0]
    path = replay._Path(case.h, replay.issuer.load_rights(), *args)
    path.step(case.batches[0].day(case.days[0]), first.ranks.queues())
    book = path.book
    original = replay._prefix(book)
    book.funds._recorded[ETF, case.days[1]] = 100
    book.funds._payments[case.days[1]] = [D("3.10")]
    recorded = deepcopy(book.funds._recorded)
    payments = deepcopy(book.funds._payments)
    before = book.funds.summary()
    changed = replay._prefix(book)
    assert changed != original == replay._prefix(path.control)
    assert book.funds.summary() == before and book.funds._recorded == recorded
    assert book.funds._payments == payments and replay._prefix(book) == changed


def test_later_reset_has_no_carried_stock_and_an_independent_offset(case, monkeypatch):
    p, days, s = case.p, case.days, case.s
    # Shift the registration into the second window. One batch spans the reset.
    days[:] = [days[0]-timedelta(days=i) for i in range(10, 0, -1)]+days[:10]
    case.h.tape = dict.fromkeys(days, ([], {}))
    case.h.panel = dict.fromkeys(days, {})
    data = market(
        case.data.events, days=days, symbols=(s,), halted={(s, d) for d in p.suspended_days},
    )
    data.audit.status_history = {s: [
        (d, "suspended" if d in p.suspended_days else "normal") for d in days
    ]}
    data.industries.update({d: {s: "bank"} for d in days})
    for bar in data.quotes.values():
        bar.low, bar.high = D(8), D(11)
    for batch, ds in zip(case.batches, [days[:4], days[4:13], days[13:]], strict=True):
        batch.days, batch.inputs = ds, data
        batch.policy.status = data.audit.status
        batch.policy.bands = {k: ("test", D(11), D(9)) for k in data.quotes}
        batch.proof.update(start=ds[0], end=ds[-1])
    base = window(days, p)
    for i in range(2):
        rows = base["accounts"]
        for key in ("blocked", "completed_closes"):
            rows[4+i][key] = rows[i].pop(key)
    case.result.update(
        continuous=base, windows=[window(days[:10], p), window(days[10:], p)],
        batches=encoded([b.proof for b in case.batches]),
    )
    monkeypatch.setattr(replay, "EXPECTED", {(0, s): 2, (2, s): 2})
    result = replay.run(case.result, case.h)
    a, _, b, _ = result["rows"]
    assert a["ages"] == [18] and b["ages"] == [8] and b["window"] == 2
    assert a["prefix_sha256"] != b["prefix_sha256"]
    assert a["outcome"]["first_signal"] == days[3]
    assert b["outcome"]["first_signal"] == days[10]
    assert a["outcome"]["trades"] == b["outcome"]["trades"] == 1
