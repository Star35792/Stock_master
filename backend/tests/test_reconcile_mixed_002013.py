"""Synthetic timeline for all four blocked books with isolated exchange scenarios."""

import gzip
import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as Row

import duckdb
import pytest

from scripts.research import reconcile_mixed_002013 as m
from tests import test_reconcile_002013_entitlement as prior

FIRST = date(2021, 3, 16)
DAYS = [
    *(FIRST-timedelta(days=i) for i in range(36, -1, -1)),
    *(m.ENTRY-timedelta(days=i) for i in range(421, -1, -1)),
    *[d for d in prior.DAYS if d <= m.RECORD][-64:],
    *[d for d in prior.DAYS if d >= m.END],
]
DAYS += [DAYS[-1]+timedelta(days=i+1) for i in range(m.venue.SAMPLE-len(DAYS))]
ROWS = [
    dict(
        name="old", interval=60, offset=36, supplemental=supp, stress=stress,
        first_signal=str(FIRST), blocked=m.BLOCK, completed_closes=523,
    )
    for supp in (False, True) for stress in (False, True)
]


def history():
    def tape(i):
        ranks = {s: [] for s in m.study.ranks.STOCKS}
        if i == 456:
            ranks["old"].append(0)
            return [[m.OLD, "test", 1, "1"]], ranks
        return [], ranks

    return Row(
        days=DAYS, proof={"synthetic": True}, store=None,
        reference={"periods": {"original": {"control_sha256": "synthetic"}}},
        funds=Row(
            days=DAYS, listings={"512480.SH": DAYS[0]}, events={}, suspended=set(), bars={},
        ),
        panel={d: {} for d in DAYS}, tape={d: tape(i) for i, d in enumerate(DAYS)},
        verify_derived=lambda: None, verify=lambda: None,
    )


def batches(h, required, *, start):
    old, last = m.OLD, m.rights.LAST
    assert not required() and start == DAYS[0]
    quotes = {}
    for i in (456, 457, *range(458, DAYS.index(last)+1)):
        day = DAYS[i]
        p = D("11.32") if i <= 458 else m.rights.PRICE
        quotes[old, day] = Row(
            symbol=old, trade_date=day, quality_status="trusted", is_suspect=False,
            is_suspended=False, adjust_type="none", security_type="stock", close=p,
            open=D("12.45") if i == 457 else p, low=D(10), high=D(13),
        )
    halts = frozenset((old, d) for d in DAYS if last < d <= m.RECORD)
    data = Row(
        marks={}, quotes=quotes, events={}, suspended_days=halts,
        industries={d: {old: "test"} for d in DAYS},
    )
    policy = Row(
        status=dict.fromkeys(quotes, "normal"),
        bands=dict.fromkeys(quotes, ("test", D("12.45"), D("10.19"))),
    )
    # The second batch must carry the now-filled stock through its last quote and halt.
    for days in (DAYS[:459], DAYS[459:]):
        yield m.venue.Batch(prior.CATALOG, data, policy, None, h.funds, {}, days, {}, halts)
        assert old in required()
    raise AssertionError("a failed account must never be continued")


def archive(h):
    return json.dumps(dict(
        version=m.study.VERSION, plan=m.study.PLAN, book_version=m.accounts.VERSION,
        fill_version=m.study.orders.VERSION, capital="50000", research_only=True,
        costs=[model.contract() for model in m.study.orders.TARIFFS],
        rules=dict(plan=m.study.PLAN, rank=m.study.ranks.VERSION), data=h.proof,
        continuous=dict(accounts=ROWS, calendar_sha256=m.digest(h.days)),
    )).encode()


@pytest.fixture
def example(monkeypatch):
    h = history()
    body = archive(h)
    compressed = gzip.compress(body)
    monkeypatch.setattr(m, "ARCHIVE_SHA", m.sha256(compressed).hexdigest())
    monkeypatch.setattr(m, "BODY_SHA", m.sha256(body).hexdigest())
    monkeypatch.setattr(m, "INPUT_SHA", m.digest(h.proof))
    read = Path.read_bytes
    path = Path("data/backtests")/m.ARCHIVE
    monkeypatch.setattr(Path, "read_bytes", lambda p: compressed if p == path else read(p))
    monkeypatch.setattr(m.evidence, "load_exchange", lambda: prior.PROOF)
    monkeypatch.setattr(m.venue, "batches", batches)
    monkeypatch.setattr(m.venue.paired.ranks, "CATALOG", prior.CATALOG.sha256)
    scope = m.venue.paired.ranks.scope
    monkeypatch.setattr(scope, "catalog", lambda con: prior.CATALOG)
    monkeypatch.setattr(scope, "verify_days", lambda con, d: None)
    monkeypatch.setattr(m.venue.replay, "prepare_market", lambda con, *a: prior.setup_market(con))
    monkeypatch.setattr(m.venue.replay, "control_digest", lambda *a: "synthetic")
    with duckdb.connect(config={"max_temp_directory_size": "0B"}) as con:
        prior.setup_market(con)
        _, sha = m.rights._marks(con, prior.CATALOG, DAYS)
    monkeypatch.setattr(m, "MARKS_SHA", sha)
    return h, compressed


def test_real_order_state_machine_to_stop_and_two_isolated_entitlements(example):
    h, _ = example
    result = m.run(h)
    assert result["accounts_sha256"] == m.digest(result["accounts"])
    assert not result["portfolio_continued"] and not result["archived_fills_available"]
    assert not result["cash_received"] and not result["new_fills"]
    for account in result["accounts"]:
        assert account["replayed_trades"] == 1 and account["completed_closes"] == 523
        assert account["old_units"] == (400 if account["stress"] else 500)
        assert account["entry"] == m.ENTRY and account["blocked"] == m.BLOCK
    for n, lo, hi in ((400, 265, 266), (500, 332, 333)):
        claim = result["claims"][str(n)]
        assert claim["strict"]["blocked"] == m.END
        assert claim["strict"]["unconverted"] == n
        assert claim["carried_value"] == n*D("10.78")
        for bound, units in (("floor", lo), ("ceil", hi)):
            scenario = claim["scenarios"][bound]
            assert scenario["estimated"] == bound and scenario["quantity"] == units
            assert len(scenario["closes"]) == 23
            for c in scenario["closes"]:
                assert c["value"] == 20*units == c["claim_value"]+c["inventory_value"]
                assert c["receivable"] == (units if c["day"] < m.evidence.DISCLOSED else 0)
                assert c["sale_ceiling"] == (units if c["day"] == m.rights.LISTED else 0)
    assert m.run(h) == result


def test_pinned_reference_checks_both_hashes_and_actual_calendar(example, monkeypatch):
    h, blob = example
    assert m._reference(blob, h, h.days) == ROWS
    with pytest.raises(ValueError, match="archive"):
        m._reference(blob+b"x", h, h.days)
    with pytest.raises(ValueError, match="calendar"):
        m._reference(blob, h, h.days[1:])
    h.proof["synthetic"] = False
    with pytest.raises(ValueError, match="market"):
        m._reference(blob, h, h.days)
    monkeypatch.setattr(m, "BODY_SHA", "changed")
    with pytest.raises(ValueError, match="content"):
        m._reference(blob, h, h.days)


@pytest.mark.parametrize("changed", [
    "block", "inventory", "successor", "tax_right", "acquired", "price", "fill", "calendar",
])
def test_never_turn_a_different_blocked_book_into_a_claim(example, monkeypatch, changed):
    h, _ = example
    audit = m._audit

    def tamper(book, row, days):
        if changed == "block":
            book.failure = "unrelated block"
        elif changed == "inventory":
            book.holdings[m.OLD] += 1
        elif changed == "successor":
            book.holdings[m.NEW] = 100
        elif changed in ("tax_right", "acquired"):
            lot, = book.stocks.tax.lots[m.OLD]
            if changed == "tax_right":
                lot = replace(lot, rights=("unresolved",))
            else:
                lot = replace(lot, acquired=lot.acquired-timedelta(days=1))
            book.stocks.tax = Row(lots={m.OLD: (lot,)})
        elif changed == "price":
            book.prices[m.OLD] = D(11)
        elif changed == "fill":
            book.fills.clear()
        else:
            book.days.pop()
        return audit(book, row, days)

    monkeypatch.setattr(m, "_audit", tamper)
    with pytest.raises(ValueError, match="different entry"):
        m.run(h)


@pytest.mark.parametrize("change", ["prices", "controls", "action", "changed_receipt"])
def test_independent_exchange_and_interrupted_segment_guards(example, monkeypatch, change):
    h, _ = example
    if change == "prices":
        monkeypatch.setattr(m, "MARKS_SHA", "changed")
    elif change == "controls":
        h.reference["periods"]["original"]["control_sha256"] = "changed"
    elif change == "action":
        proof = replace(prior.PROOF, action=replace(prior.PROOF.action, election="unknown"))
        monkeypatch.setattr(m.evidence, "load_exchange", lambda: proof)
    else:
        proofs = iter([prior.PROOF, replace(prior.PROOF, sha256="changed")])
        monkeypatch.setattr(m.evidence, "load_exchange", lambda: next(proofs))
    with pytest.raises(ValueError, match="exchange|controls"):
        m.run(h)
