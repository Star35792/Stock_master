"""Broker deletion occurs on the decision date and before any replacement ranks."""

from collections import deque
from datetime import timedelta
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import (
    liquidity_exclusion as ex,
    liquidity_export as report,
    liquidity_recheck as audit,
    liquidity_replay as replay,
    liquidity_verify as verify,
)
from tests.test_mixed_cash_account import DAYS, PICKS, S, environment


def pool():
    dates = DAYS[0]
    labels = {f"s{i}": ex.SECTOR if i < 10 else "bank" for i in range(50)}
    histories = {k: deque(maxlen=32) for k in ("all", "ex")}
    universe = SimpleNamespace(admits=lambda s, d: True)
    rows = [
        (dates, f"s{i}", D(60-i), D(1), D(2), D(1), D(-1), D(), D(1),
         D(10 if i in (0, 11, 18) else 5), True) for i in range(50)
    ]
    return rows, labels, histories, universe


def test_industry_deletion_before_liquidity_and_peer_estimation():
    rows, labels, history, listings = pool()
    day = ex.screen_day(DAYS[0], rows, labels, history, listings, True)
    full, reduced = day["all"][0], day["ex"][0]
    assert day["all"][1]["liquid"] == 40
    assert day["ex"][1]["liquid"] == 32
    assert "s0" in history["all"][0] and "s0" not in history["ex"][0]
    frames = ex.select(full, reduced, rows)
    assert [p.symbol for p in frames["L"].queue] == ["s0", "s11"]
    assert [p.symbol for p in frames["LV"].queue] == ["s11"]
    assert [p.symbol for p in frames["LN"].queue] == ["s11", "s18"]
    assert [p.symbol for p in frames["MN"].queue] == ["s10", "s11"]
    assert ex.breadth(frames, tuple(frames))["LN_MN_overlap"] == 1
    assert frames["LN"].candidates("LN") == frames["LN"].queue
    with pytest.raises(ValueError, match="policy"):
        frames["LN"].candidates("L")
    with pytest.raises(ValueError, match="sector"):
        ex.frame("LN", full, full.queue)
    with pytest.raises(ValueError, match="shortlist"):
        ex.frame("LV", full, full.queue*2)


def test_reclassification_preserves_held_trend_and_original_universe():
    rows, labels, history, listings = pool()
    old = ex.screen_day(DAYS[0], rows, labels, history, listings, True)
    labels["s11"], labels["s0"] = ex.SECTOR, "bank"
    day = ex.screen_day(DAYS[1], rows, labels, history, listings, True)
    assert "s11" in old["ex"][0].evidence
    assert "s11" not in day["ex"][0].evidence
    assert day["ex"][0].trend["s11"] == D(1)
    assert "s0" in day["ex"][0].evidence
    assert "s11" in day["all"][0].evidence
    assert old["ex"][0].evidence["s11"].industry == "bank"
    assert old["all"][0].evidence["s0"].industry == ex.SECTOR


@pytest.mark.parametrize("case", ["gap", "overlap", "tail", "unknown", "source", "valid"])
def test_classification_history_every_future_session_after_first_label(case):
    begin, end = DAYS[0], DAYS[10]
    border = DAYS[5]
    start2 = border+timedelta(days={"gap": 1, "overlap": -1}.get(case, 0))
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS lake;
            CREATE SCHEMA lake.market;
            CREATE TABLE lake.market.security_industry_history(
                symbol VARCHAR, effective_from DATE, effective_to DATE,
                industry VARCHAR, source_name VARCHAR)
        """)
        con.executemany(
            "INSERT INTO lake.market.security_industry_history VALUES (?,?,?,?,?)", [
                [S, begin, border, "bank", "sw_industry_history"],
                [S, start2, end if case == "tail" else None,
                 "unknown" if case == "unknown" else ex.SECTOR,
                 None if case == "source" else "sw_industry_history"],
            ],
        )
        if case == "valid":
            assert report.coverage(con, [begin, end])[:2] == (2, 1)
        else:
            with pytest.raises(ValueError, match="classification"):
                report.coverage(con, [begin, end])



@pytest.mark.parametrize("fee", replay.book.FEES)
def test_open_sale_still_catches_reclassification_and_cash_expiry(fee):
    batch = environment()
    account, seen = next(
        (a, s) for f, a, s in replay.books(("LN",), batch.funds, DAYS, ("LN",))
        if f == fee and not a.setup.supplemental and not a.setup.offset
    )
    batch.inputs.industries[DAYS[21]][S] = ex.SECTOR
    value = ex.panel.Evidence("bank", D(1), D(2), D(1), D(1), D(".5"), D(".25"))
    for i, d in enumerate(DAYS):
        close = ex.Frame(d, "LN", tuple(PICKS[:1]) if not i else (), {S: value}, {S: D(1)})
        replay.step(account, batch.day(d), {"LN": close}, seen)
    row = account.record(fee)
    assert row["trades"] == 2 and row["exits"] == {"end": 1}
    assert seen == [(DAYS[21], S)] and not account.holdings
    assert row["fees"]["commission"] == D(2)
    assert row["final"] == D(50040)-row["friction"]
    assert ("trace" in row) is (fee != "stress")


def test_account_grid_cannot_double_count_a_good_offset_or_hide_a_bad_one():
    rows = [
        dict(name=n, supplemental=s, fee=f, offset=o)
        for n, s, f, o in product(ex.ARMS, (False, True), replay.book.FEES, replay.run.OFFSETS)
    ]
    verify.census(rows, ex.ARMS)
    for broken in (rows[:-1], rows[:-1]+rows[:1], rows+rows[:1]):
        with pytest.raises(ValueError, match="household"):
            verify.census(broken, ex.ARMS)


def test_block_pnl_and_trades_must_close_back_to_the_same_equity():
    record = dict(
        name="LN", supplemental=False, offset=0, fee="F", completed_closes=240, pending_tax="0",
        audit=dict(orders=3, bought=1, rejected_buys=1, rejected_sales=0, max_days=29),
        trades=2, sources={"test": 2}, exits={"month": 1}, blocks=["2.50"], final="50002.50",
    )
    verify.verify_row(record, {"sessions": 240})
    for change in (dict(blocks=["2.51"]), dict(trades=1), dict(pending_tax="1")):
        with pytest.raises(ValueError, match="inconsistent"):
            verify.verify_row(record | change, {"sessions": 240})
    with pytest.raises(ValueError, match="failure evidence"):
        verify.verify_row(dict(blocked="failed", failed_on=None), {})


def test_signed_losses_do_not_vanish_in_reconstructed_sector_or_period_gains():
    account = dict(
        blocks=list(map(D, (1, -4, 1, 12, -3, 1))), sectors={"bank": D(10), "a": D(-2)},
        counts={"a": 1, "bank": 2}, symbols={"x": D(8)}, exits={"month": D(8)},
        n=3, positive=2, rejects=0, sessions=1440,
    )
    group = [account]*20
    result = audit.describe(group)
    assert result["profit"] == 8 and result["ex4"] == -4
    assert result["positive_ex4"] == 0 and result["worst"][0] == ("a", 20, -2)
    assert result["n"] == 60 and result["broker_trips"] == 0
    with pytest.raises(ValueError, match="incomplete"):
        audit.describe(group[:-1])
    with pytest.raises(ValueError, match="unreconciled"):
        audit.describe(group[:-1]+[account | {"sectors": {}}])
