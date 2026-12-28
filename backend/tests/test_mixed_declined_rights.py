"""Non-subscription on three reviewed stocks. No network or persistent inputs."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest.stock_scenario import ExDateEvent, UnsettledStockAction
from scripts.ingest import collect_main_board_rights as issuer
from scripts.research import (
    mixed_account_market as venue,
    mixed_cash_account as account,
    mixed_declined_rights as rights,
    mixed_stock_actions as parent,
)
from tests.test_mixed_stock_actions import CASH, ETF, NONE, UNKNOWN, T, market, settle


@pytest.fixture
def proofs():
    # Synthetic receipt identities. The live runner loads the verified observations itself.
    stamp = "2024-01-29T00:01:00+00:00"
    receipts = tuple(
        issuer.Receipt(
            doc.number, i, i+100, doc.packet_sha256, doc.pdf_sha256, stamp, stamp, stamp,
        ) for i, (_, doc) in enumerate(issuer._documents(), 1)
    )
    return issuer._market(receipts, {x.key: issuer._control_hash(x) for x in issuer.ISSUES})


def sample(proof):
    s, end = proof.symbol, proof.ex_date
    days = [proof.record_date-timedelta(days=1), proof.record_date, *proof.suspended_days, end]
    event = ExDateEvent(D(0), D(0), "unsupported", (proof.ratio, proof.price))
    data = market(
        {end: {s: event}}, days=days, symbols=(s, T),
        halted={(s, d) for d in proof.suspended_days},
    )
    data.audit.status_history = {
        s: [(d, "suspended" if d in proof.suspended_days else "normal") for d in days]
    }
    return days, data


@pytest.mark.parametrize("key", list(issuer.ACTIONS))
def test_cash_account_keeps_halted_value_and_declines_without_second_dilution(proofs, key):
    p = proofs[key]
    days, inputs = sample(p)
    s = p.symbol
    for bar in inputs.quotes.values():
        bar.low, bar.high = D(8), D(11)
    inputs.quotes[key].close = D(9)
    inputs.industries.update({d: {s: "bank"} for d in days})
    catalog = Row(admits=lambda *_: True, can_add=lambda *args: args[-1] == "normal")
    policy = Row(
        status=inputs.audit.status,
        bands={k: ("test", D(11), D(9)) for k in inputs.quotes},
    )
    funds = Row(listings={ETF: days[0]}, days=days, events={}, suspended=set(), bars={})
    batch = venue.Batch(
        catalog, inputs, policy, NONE, funds, {}, days, {}, frozenset(inputs.suspended_days),
    )
    pick = account.orders.rank.Pick(s, "bank", D(1), "old")
    outcomes = []
    for supplement, verified in ((False, False), (True, False), (False, True)):
        book = account.Book(
            account.Setup("old", 20, 0, supplement, False), funds, trace=True,
        )
        if verified:
            book.stocks = rights.Ledger(proofs)
        for d in days:
            book.step(batch.day(d), {"old": [pick]})
        outcomes.append(book.outcome(days))
    strict, loose, result = outcomes
    assert strict["blocked"].startswith("unsupported held action")
    assert strict["completed_closes"] == 8
    for field in ("equity_sha256", "fills_sha256", "orders_sha256", "fees", "stock_pnl", "tax"):
        assert result[field] == loose[field]
    assert result["stock_actions"] != loose["stock_actions"]
    assert result["declined"] == result["trades"] == 1
    assert result["trace"]["holdings"] == {s: (500, D(9))}
    daily = result["trace"]["daily"]
    assert all(item[3] == 5000 and not item[5] for item in daily[1:-1])
    assert daily[-1][1] == 50000-result["friction"]-500
    assert daily[-1][2] == daily[1][2] and daily[-1][3:] == (4500, 0, 0)
    assert inputs.events[p.ex_date][s].rights_terms == (p.ratio, p.price)
    assert result["trace"]["stock"]["version"] == rights.VERSION
    note, = result["trace"]["stock"]["verified_declines"]
    assert note["held"] == 500 and not note["added"] and not note["cash_effect"]
    assert note["action_id"] == p.action[0] and note["market_sha256"] == p.sha256


def test_record_day_sale_and_cash_restart_mid_halt_do_not_create_entitlement(proofs):
    p = next(iter(proofs.values()))
    days, inputs = sample(p)
    for start in range(len(days)):
        reports = []
        for book in (parent.Ledger(), rights.Ledger(proofs)):
            held = {}
            for i, d in enumerate(days[start:], start):
                buys = {p.symbol: 100} if i == 0 else {}
                sells = {p.symbol: 100} if i == 1 and start == 0 else {}
                blocked, _ = settle(book, held, d, inputs, buys=buys, sells=sells)
                if i >= 2:
                    assert p.symbol in blocked
            assert not held
            reports.append(book.summary())
        assert reports[0] == reports[1] and reports[1]["declined_rights"] == 0


def test_same_day_other_dividend_and_fifo_basis_survive_a_batch_boundary(proofs):
    p = next(iter(proofs.values()))
    first = sample(p)[1]
    days, second = sample(p)
    second.events[p.ex_date][T] = CASH
    held, book = {ETF: 100}, rights.Ledger(proofs)
    settle(book, held, days[0], first, buys={T: 200})
    settle(book, held, days[1], first, buys={p.symbol: 300})
    initial = book.tax.lots[p.symbol]
    for i, day in enumerate(days[2:-1]):
        data = first if i < 3 else second
        assert settle(book, held, day, data) == (frozenset({p.symbol}), D())
    assert settle(book, held, p.ex_date, second) == (frozenset({p.symbol, T}), D(200))
    assert held == {p.symbol: 300, T: 200, ETF: 100}
    assert book.tax.lots[p.symbol] == initial and not book.receivable
    after = p.ex_date+timedelta(days=1)
    assert settle(book, held, after, market(days=[after]), sells={T: 200})[1] == -40
    report = book.summary()
    assert report["tax"]["sold_basis"] == 200 and report["declined_rights"] == 1
    assert not report["estimated_shares"] and not report["tax"]["credit_shares"]
    assert report["cash_paid"] == 200 and report["net_cash"] == 160


def test_unresolved_other_event_remains_strict_and_does_not_half_apply(proofs):
    p = next(iter(proofs.values()))
    days, data = sample(p)
    held, book = {}, rights.Ledger(proofs)
    settle(book, held, p.record_date, data, buys={T: 100, p.symbol: 100})
    for day in days[2:-1]:
        settle(book, held, day, data)
    data.events[p.ex_date][T] = UNKNOWN
    with pytest.raises(UnsettledStockAction, match="unsupported"):
        book.open(p.ex_date, held, data, NONE)
    assert held == book.tax.positions == {T: 100, p.symbol: 100}
    del data.events[p.ex_date][T]
    settle(book, held, p.ex_date, data)
    assert book.summary()["declined_rights"] == 1
    assert len(book.summary()["verified_declines"]) == 1


@pytest.mark.parametrize("bad", ["missing", "wrong", "reused", "clock", "duplicate"])
def test_proofs_must_match_the_three_unique_raw_pairs(proofs, bad):
    keys = list(proofs)
    first, second = proofs[keys[0]], proofs[keys[1]]
    if bad == "missing":
        del proofs[keys[0]]
    elif bad == "wrong":
        proofs[keys[0]] = replace(first, price=D(99))
    elif bad == "reused":
        proofs[keys[0]] = second
    elif bad == "clock":
        proofs[keys[0]] = replace(first, suspended_days=first.suspended_days[:-1])
    else:
        issue = issuer.ISSUES[0]
        packet = replace(first.receipts[0], snapshot_id=second.receipts[0].snapshot_id)
        proofs[keys[0]] = issuer._proof(issuer._rows(
            issue, (packet, first.receipts[1]), first.controls_sha256,
        ))
    with pytest.raises(ValueError):
        rights.Ledger(proofs)


@pytest.mark.parametrize("bad", [
    "status", "absent", "quote", "mark", "calendar", "event", "position", "skipped",
])
def test_invalid_halt_or_changed_inventory_keeps_the_account_blocked(proofs, bad):
    p = next(iter(proofs.values()))
    s, halt = p.symbol, p.suspended_days[1]
    key = s, halt
    _, data = sample(p)
    held, book = {}, rights.Ledger(proofs)
    settle(book, held, p.record_date, data, buys={s: 100})
    settle(book, held, p.suspended_days[0], data)
    if bad == "status":
        data.audit.status_history[s].append((halt, "normal"))
    elif bad == "absent":
        del data.audit.status_history
    elif bad == "quote":
        data.quotes[key] = data.quotes[s, p.record_date]
    elif bad == "mark":
        data.marks[key] = object()
    elif bad == "calendar":
        data.calendar[s].append(halt)
    elif bad == "event":
        data.events[halt] = {s: CASH}
    elif bad == "position":
        held[s] += 100
    else:
        halt = p.suspended_days[2]
    with pytest.raises(UnsettledStockAction, match="rights"):
        book.open(halt, held, data, NONE)
    with pytest.raises(UnsettledStockAction, match="unresolved rights"):
        book.summary()


@pytest.mark.parametrize("bad", [
    "source", "missing", "status", "history", "adjusted", "mark", "quote", "open",
    "no_event", "unknown", "price", "ratio", "decimal",
])
def test_unverified_resumption_never_permits_non_subscription(proofs, bad):
    p = next(iter(proofs.values()))
    s, end = key = p.symbol, p.ex_date
    _, data = sample(p)
    held, book = {}, rights.Ledger(proofs)
    settle(book, held, p.record_date, data, buys={s: 100})
    for d in p.suspended_days:
        settle(book, held, d, data)
    if bad == "source":
        data.quotes[key].source_name = " "
    elif bad == "missing":
        del data.quotes[key].source_name
    elif bad == "status":
        data.audit.status[key] = "st"
    elif bad == "history":
        data.audit.status_history[s].pop()
    elif bad == "adjusted":
        data.quotes[key].adjust_type = "forward"
    elif bad == "mark":
        data.marks[key] = object()
    elif bad == "quote":
        del data.quotes[key]
    elif bad == "open":
        data.quotes[key].open = None
    elif bad == "no_event":
        del data.events[end][s]
    elif bad == "unknown":
        data.events[end][s] = UNKNOWN
    else:
        terms = (p.ratio+D(1), p.price) if bad == "ratio" else (p.ratio, p.price+D(1))
        change = dict(cash_per_share=0) if bad == "decimal" else dict(rights_terms=terms)
        data.events[end][s] = replace(data.events[end][s], **change)
    with pytest.raises(UnsettledStockAction, match="resumption"):
        book.open(end, held, data, NONE)
    assert held == book.tax.positions == {s: 100}


def test_dated_prefix_reads_no_future_market_data_and_requires_a_close(proofs):
    p = next(iter(proofs.values()))
    s, end = p.symbol, p.ex_date
    held, book = {}, rights.Ledger(proofs)
    for d in (p.record_date, *p.suspended_days):
        halted = d != p.record_date
        data = market(days=[d], symbols=(s, T), halted={(s, d)} if halted else set())
        data.audit.status_history = {s: [(d, "suspended" if halted else "normal")]}
        settle(book, held, d, data, buys=None if halted else {s: 100})
        with pytest.raises(UnsettledStockAction, match="unresolved rights"):
            book.summary()
    event = ExDateEvent(D(), D(), "unsupported", (p.ratio, p.price))
    data = market({end: {s: event}}, days=[end], symbols=(s, T))
    data.audit.status_history = {s: [(end, "normal")]}
    data.quotes[s, end].close = None
    assert book.open(end, held, data, NONE) == frozenset({s})
    with pytest.raises(UnsettledStockAction, match="missing rights close"):
        book.close(end, held, {}, {})
    data.quotes[s, end].close = D(9)
    with pytest.raises(ValueError, match="does not permit a trade"):
        book.close(end, held, {}, {s: 100})
    assert book.close(end, held, {}, {}) == 0
    assert book.summary()["verified_declines"][0]["held"] == 100


def test_no_record_balance_or_unreviewed_issue_still_blocks(proofs):
    p = next(iter(proofs.values()))
    s, end = p.symbol, p.ex_date
    days, data = sample(p)
    book, held = rights.Ledger(proofs), {}
    settle(book, held, days[0], data, buys={s: 100, T: 100})
    with pytest.raises(UnsettledStockAction, match="no rights record"):
        book.open(end, held, data, NONE)
    other = end+timedelta(days=1)
    fresh = market({other: {T: data.events[end][s]}}, days=[other], symbols=(s, T))
    with pytest.raises(UnsettledStockAction, match="unsupported"):
        book.open(other, held, fresh, NONE)
