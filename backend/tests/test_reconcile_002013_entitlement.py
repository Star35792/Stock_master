"""In-memory blocked accounts, stock statuses and unadjusted exchange marks."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest.engine import BacktestTrade, EquitySnapshot
from scripts.ingest import collect_002013_exchange as x
from scripts.research import (
    main_board_eligibility as scope,
    reconcile_002013_entitlement as r,
)

FIRST = date(2023, 1, 30)
DAYS = [
    d for i in range(160)
    if (d := x.LISTED - timedelta(days=159-i)).weekday() < 5 and d != date(2023, 4, 5)
]
CATALOG = scope.Universe({
    symbol: scope.Listing(
        symbol, symbol[:6], symbol[-2:], "stock", "CNY", date(2008, 1, 1), ended,
    ) for symbol, ended in ((x.OLD, x.END), (x.NEW, None))
}, "catalog")
PROOF = x.Exchange(
    r.ledger.ShareAction(
        x.MARKET, x.OLD, "exchange", x.RECORD, x.END, x.END, x.EVIDENCE_SHA256,
        successor=x.NEW, ratio=x.RATIO, credit_date=x.DISCLOSED, tradable_date=x.LISTED,
        fraction_rule="largest_remainder", election="confirmed", election_source="no_exercise",
    ), x.REGISTERED, x.DISCLOSED, x.EVIDENCE_SHA256, "synthetic", (),
)


def setup_market(con):
    con.execute("""
        ATTACH ':memory:' AS control;
        CREATE SCHEMA control.market;
        CREATE SCHEMA market;
        CREATE TABLE market.corporate_action(symbol VARCHAR,ex_date DATE,record_date DATE)
    """)
    con.execute("""
        CREATE TABLE control.market.security_status_event AS
        SELECT ? AS symbol,d AS trade_date, if(d=?, 'normal', 'suspended') status,
               'status' source_name,1 batch_id
        FROM (SELECT unnest(?) AS d) WHERE d BETWEEN ? AND ?
        UNION ALL SELECT ?, d,'normal','status',2
        FROM (SELECT unnest(?) AS d) WHERE d BETWEEN ? AND ?
    """, [x.OLD, r.LAST, DAYS, r.LAST, x.RECORD, x.NEW, DAYS, x.RECORD, x.LISTED])
    con.execute("""
        CREATE TABLE market.daily_bar AS SELECT symbol,trade_date,'stock' security_type,
        'none' adjust_type, if(symbol=?,10.78,20.00)::DECIMAL(18,4) AS close,
        false is_suspended, 'trusted' quality_status, false is_suspect, 'bars' source_name
        FROM control.market.security_status_event WHERE status='normal'
    """, [x.OLD])


@pytest.fixture
def market():
    with duckdb.connect(config={"threads": 1, "max_temp_directory_size": "0B"}) as con:
        setup_market(con)
        yield con


def make_state(key):
    state = r.paired.Account(key[-1], CATALOG)
    book = state.book
    book.daily = [
        EquitySnapshot(d, D(49000), D(1000), D(50000)) for d in DAYS if d <= x.RECORD
    ]
    book.positions[x.OLD] = 200
    book.prices[x.OLD] = r.PRICE
    book.retry_sells[x.OLD] = 0
    book.trades.append(BacktestTrade(
        DAYS[DAYS.index(FIRST)-1], FIRST, x.OLD, "buy", 200, D(10), D(10), D(5), D(47995),
    ))
    book.audit.update(buy_normal=1, buy_SZ=1)
    state.failure = dict(blocked=r.BLOCK, trades_before_block=1)
    return state


@pytest.fixture
def archives():
    states = {key: make_state(key) for key in r.KEYS}
    rows = [
        dict(interval=k, offset=i, name=n, mode=m, row=state.outcome(DAYS, [], []))
        for (k, i, n, m), state in states.items()
    ]
    old = dict(accounts=[], calendar_sha256=r.replay.digest(DAYS))
    return (
        states, dict(periods=dict(continuous=old)),
        dict(periods=dict(continuous={**old, "accounts": rows})),
    )


def test_original_rows_and_distinct_close_only_entitlements(market, archives):
    result = r._reconcile(market, CATALOG, DAYS, DAYS, *archives, PROOF)
    assert len(result["accounts"]) == 8
    assert len({(x["offset"], x["mode"]) for x in result["accounts"]}) == 8
    assert all(row["stale_orders"] == 1 for row in result["accounts"])
    assert result["theoretical"] == D("132.94")
    assert result["carried_value"] == D(2156)
    assert result["strict"]["blocked"] == x.END and result["strict"]["unconverted"] == 200
    assert "fractional allocation" in result["strict"]["reason"]
    for bound, quantity in (("floor", 132), ("ceil", 133)):
        path = result["scenarios"][bound]
        assert path["estimated"] == bound and path["quantity"] == quantity
        assert len(path["closes"]) == 23 and path["closes"][0]["day"] == x.END
        for point in path["closes"]:
            d = point["day"]
            assert point["mark_date"] == d
            assert point["value"] == point["inventory_value"] + point["claim_value"] == 20*quantity
            assert point["receivable"] == (quantity if d < x.DISCLOSED else 0)
            assert point["inventory"] == (quantity if d >= x.DISCLOSED else 0)
            assert point["frozen"] == (quantity if x.DISCLOSED <= d < x.LISTED else 0)
            assert point["sale_ceiling"] == (quantity if d == x.LISTED else 0)
    for state in archives[0].values():
        assert dict(state.book.positions) == {x.OLD: 200}
        assert state.book.retry_sells == {x.OLD: 0} and len(state.book.trades) == 1
    assert r._reconcile(market, CATALOG, DAYS, DAYS, *archives, PROOF) == result


def test_suspension_does_not_borrow_a_reopening_or_allow_a_sale(market):
    for d in (x.END, x.LISTED):
        market.execute("""
            UPDATE control.market.security_status_event SET status='suspended' WHERE trade_date=?
        """, [d])
        market.execute("DELETE FROM market.daily_bar WHERE trade_date=?", [d])
    market.execute("UPDATE market.daily_bar SET close=25 WHERE trade_date>?", [x.END])
    marks, _ = r._marks(market, CATALOG, DAYS)
    first, second, *_, last = r._trace(PROOF.action, marks, bound="ceil")["closes"]
    assert first["suspended"] and first["mark"] == 20 and first["mark_date"] == x.RECORD
    assert second["mark"] == 25 and second["mark_date"] == second["day"]
    assert last["sale_ceiling"] == 0 and last["mark_date"] < x.LISTED
    assert last["inventory"] == 133 and last["inventory_value"] == 3325


@pytest.mark.parametrize("query", [
    "UPDATE market.daily_bar SET is_suspect=true WHERE trade_date='2023-03-17'",
    "UPDATE market.daily_bar SET quality_status='bad' WHERE trade_date='2023-03-17'",
    "DELETE FROM market.daily_bar WHERE trade_date='2023-03-17'",
    "UPDATE market.daily_bar SET close=0 WHERE trade_date='2023-03-17'",
    "UPDATE market.daily_bar SET close=9 WHERE trade_date='2023-02-07'",
    "UPDATE control.market.security_status_event SET batch_id=NULL",
    "UPDATE control.market.security_status_event SET status='suspended'",
    "INSERT INTO market.daily_bar FROM market.daily_bar",
    "DELETE FROM control.market.security_status_event WHERE trade_date='2023-03-17'",
])
def test_fail_closed_for_unusable_price_or_status(market, query):
    market.execute(query)
    with pytest.raises(ValueError):
        r._marks(market, CATALOG, DAYS)


@pytest.mark.parametrize("error", ["trade", "new", "old", "daily", "mark", "block"])
def test_unverified_holding_or_archive_is_never_reconciled(market, archives, error):
    states, _, anchor = archives
    book = states[r.KEYS[0]].book
    if error == "trade":
        anchor["periods"]["continuous"]["accounts"][0]["row"]["trades_sha256"] = "old"
    elif error == "new":
        book.positions[x.NEW] = 100
    elif error == "old":
        book.positions[x.OLD] = 100
    elif error == "mark":
        book.prices[x.OLD] = D(11)
    elif error == "daily":
        book.daily.pop()
    else:
        states[r.KEYS[0]].failure["blocked"] = "different stop"
    with pytest.raises(ValueError):
        r._accounts(market, DAYS, *archives)


@pytest.mark.parametrize("symbol,ex,record", [
    (x.OLD, r.LAST, FIRST), (x.OLD, x.LISTED, x.RECORD), (x.NEW, x.DISCLOSED, None),
])
def test_nonempty_entitlement_history_needs_an_independent_tax_review(
    market, archives, symbol, ex, record,
):
    market.execute("INSERT INTO market.corporate_action VALUES(?,?,?)", [symbol, ex, record])
    with pytest.raises(ValueError, match="unresolved distribution"):
        r._accounts(market, DAYS, *archives)


def test_retrace_only_the_current_uninterrupted_position():
    def fill(d, side, q):
        return SimpleNamespace(symbol=x.OLD, side=side, quantity=q, trade_date=d)

    recent = [
        fill(FIRST, "buy", 200), fill(FIRST+timedelta(days=1), "sell", 100),
        fill(FIRST+timedelta(days=2), "buy", 100),
    ]
    previous = [fill(DAYS[0], "buy", 200), fill(DAYS[1], "sell", 200)]
    assert r._entry(previous+recent) == FIRST
    for trades in (recent[1:], [fill(FIRST, "buy", 300)], [fill(x.END, "buy", 200)]):
        with pytest.raises(ValueError):
            r._entry(trades)


def test_halt_without_successor_price_cannot_use_the_old_security_or_a_later_close(market):
    market.execute("""
        UPDATE control.market.security_status_event SET status='suspended'
        WHERE symbol='600372.SH' AND trade_date='2023-03-16'
    """)
    market.execute("DELETE FROM market.daily_bar WHERE trade_date='2023-03-16'")
    with pytest.raises(ValueError, match="earlier successor mark"):
        r._marks(market, CATALOG, DAYS)


def test_never_confuse_a_different_blocker_with_rounding(market):
    marks, _ = r._marks(market, CATALOG, DAYS)
    with pytest.raises(r.ledger.UnresolvedAction, match="unknown shareholder election"):
        r._trace(replace(PROOF.action, election="unknown"), marks)


def test_three_verified_segments_and_independent_archive_hash(monkeypatch, archives):
    _, past, anchor = archives
    files = {"synthetic": "sha"}
    anchor.update(
        market_sha256=r.replay.digest(files), suspensions={label: label for label in r.SEGMENTS},
    )
    monkeypatch.setattr(r.evidence, "load_exchange", lambda: PROOF)
    monkeypatch.setattr(r.a, "current", lambda: (
        anchor, past, {"periods": anchor["suspensions"]}, DAYS, None, files, [],
    ))
    monkeypatch.setattr(r.replay, "verified_files", lambda *_: files)
    monkeypatch.setattr(r.carry, "verify_status", lambda: DAYS)
    monkeypatch.setattr(r.suspended, "sources", lambda con, label, days: SimpleNamespace(
        sha256=label,
    ))
    seen = []

    @contextmanager
    def segment(con, store, label, *args):
        seen.append(label)
        setup_market(con)
        yield CATALOG, (label,), DAYS if label == "original" else []

    def advance(con, market, facts, states, tape, block, count):
        assert tuple(states) == r.KEYS
        if block:
            states.update({key: make_state(key) for key in r.KEYS})

    monkeypatch.setattr(r.original, "market_segment", segment)
    monkeypatch.setattr(r.a, "advance_accounts", advance)
    result = r.run()
    assert tuple(seen) == r.SEGMENTS
    assert result["new_fills"] == result["cash_received"] == 0
    assert not result["portfolio_continued"] and not result["pit_verified"]
    assert not result["tradability_verified"] and not result["tax_lots_verified"]
    assert result["evidence_sha256"] == x.EVIDENCE_SHA256
    monkeypatch.setattr(r.replay, "verified_files", lambda *_: {"synthetic": "other"})
    with pytest.raises(ValueError, match="changed status"):
        r.run()
