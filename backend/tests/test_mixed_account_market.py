from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import UnsettledStockAction
from scripts.research import mixed_account_market as v

A, B = date(2025, 4, 1), date(2025, 4, 2)
S, F = "600000.SH", "512480.SH"


def session(*, close=D("10.00"), status="normal", confirmed=False, listed=True):
    k = S, B
    bar = Row(
        symbol=S, trade_date=B, open=D(10), close=close, quality_status="trusted",
        is_suspect=False, is_suspended=False, adjust_type="none", security_type="stock",
    )
    halted = status in ("suspended", "delisted")
    data = Row(
        quotes={} if halted else {k: bar}, industries={B: {S: "bank"}}, marks={},
        suspended_days={k} if halted else set(),
    )
    pool = Row(admits=lambda s, d: listed, can_add=lambda s, d, st: st == "normal")
    policy = Row(status={k: status}, bands={k: ("test", D(11), D(9))})
    funds = Row(
        listings={F: A}, bars={(F, B): Row(open=D("1.002"), close=D("1.01"))},
        suspended=set(),
    )
    batch = v.Batch(pool, data, policy, None, funds, {(F, B): (D("1.1"), D(".9"))},
                    [B], {}, frozenset({k} if confirmed else ()))
    return batch.day(B)


def test_open_does_not_read_same_day_closing_data_and_close_cannot_use_bad_price():
    today = session(close=D("5.0001"))
    assert today.auction(S) == session().auction(S)
    assert today.auction(F)[0].opening == D("1.002")
    with pytest.raises(UnsettledStockAction, match="invalid close"):
        today.mark(S)
    with pytest.raises(UnsettledStockAction, match="invalid close"):
        today.reservation(S)


def test_distinct_instruments_and_no_missing_fund_band_fallback():
    day = session()
    assert day.reservation(S) == (D(11), D(9))
    assert day.reservation(F) == (D("1.111"), D(".909"))
    assert day.industry(F) == "半导体" and day.industry(S) == "bank"
    day.batch.limits.clear()
    assert day.auction(F) == (None, "missing_band")
    assert session(status="st").reservation(S) == (None, D("9.5"))
    assert session(status="unknown").auction(S)[0] is None
    with pytest.raises(ValueError):
        v.asset("300001.SZ")


def test_suspended_needs_valid_prior_and_termination_cannot_carry_a_stale_mark():
    t = session(status="suspended", confirmed=True)
    assert t.mark(S, D("8.97")) == D("8.97")
    assert t.reservation(S) == (None, None)
    for prior in (None, D(0), D("1.112"), 1):
        with pytest.raises(UnsettledStockAction):
            t.mark(S, prior)
    for day in (session(status="suspended"), session(status="delisted"),
                session(status="suspended", confirmed=True, listed=False)):
        with pytest.raises(UnsettledStockAction):
            day.mark(S, D("8.97"))


@pytest.mark.parametrize("bad", ["delisted", "normal", "unknown", "empty", "quote", "mark"])
def test_suspension_key_alone_is_insufficient_evidence(bad):
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
        con.execute("""
            CREATE TABLE control.market.security_status_event AS
            SELECT ? symbol, ? trade_date, 'suspended' status, 'proof' source_name, 3 batch_id
        """, [S, B])
        data = Row(quotes={}, marks={}, suspended_days={(S, B)})
        assert v.confirmed(con, data, [B]) == {(S, B)}
        if bad in ("quote", "mark"):
            getattr(data, bad+"s")[S, B] = "conflict"
        else:
            con.execute("""
                INSERT INTO control.market.security_status_event VALUES (?, ?, ?, ?, 4)
            """, [S, B, "suspended" if bad == "empty" else bad, "" if bad == "empty" else "b"])
        assert not v.confirmed(con, data, [B])


def test_changed_derived_values_block_reusing_an_in_memory_history(monkeypatch):
    tape = {A: ([], {})}
    h = Row(
        days=[A], tape=tape, proof={"stocks": v.replay.digest([(A, [], {})])},
        funds=Row(evidence_sha256=v.RECEIPTS), limits={}, panel={A: {}},
    )
    monkeypatch.setattr(v.fund, "signals", lambda m: ({A: {}}, {
        "signals_sha256": v.checks.SIGNALS, "price_limits": {"bands_sha256": v.checks.BANDS},
    }))
    monkeypatch.setattr(v.fund, "bands", lambda m: {})
    v.History.verify_derived(h)
    h.limits[F, A] = (D("1.1"), D(".9"))
    with pytest.raises(ValueError, match="price limit"):
        v.History.verify_derived(h)
    h.limits.clear()
    tape[A][0].append("changed")
    with pytest.raises(ValueError, match="tape"):
        v.History.verify_derived(h)
