from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

DAYS = [date(2025, 2, 10)+timedelta(days=i) for i in range(5)]
A, B, C, E, F = DAYS
NAMES = [f"60000{i}.SH" for i in range(1, 9)]
S = NAMES[0]


def market(con, events, *, block=False):
    quotes = {
        (S, d): Row(
            symbol=S, trade_date=d, security_type="stock", adjust_type="none",
            open=D(10), close=D(10), limit_up=D(11), limit_down=D(9), pre_close=D(10),
            is_suspended=False, special_treatment_status="normal",
            quality_status="trusted", is_suspect=False,
        ) for d in DAYS
    }
    if block:
        quotes[S, C].limit_down = D("9.50")
    con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
    con.execute("CREATE TABLE panel AS SELECT ? AS symbol, unnest(?) AS trade_date", [S, DAYS])
    con.execute("""
        CREATE TABLE control.market.security_status_event AS
        SELECT *, 'normal' status, 'vendor' source_name, 1 batch_id FROM panel
    """)
    calendar = {S: DAYS}
    audit = small.StatusAudit(con, calendar, events, D(2), stored_quotes=quotes)
    inputs = small.replay.ReplayInputs(
        quotes, calendar, {}, events, {d: {S: S} for d in DAYS}, audit,
    )
    return inputs, audit.with_adjacent_closes(quotes, events, DAYS)


def sliced(con, data, weights, mode="base"):
    state = carry.Account(mode)
    for d in DAYS:
        state.apply(con, data, [d], {d: weights[d]} if d in weights else {}, True)
        assert not state.book.holdings and state.book.policy is None
    return state.summary(DAYS, list(weights), [4]), state


def test_global_clock_does_not_restart_or_skip_across_periods():
    days = list(range(2210))
    for i in range(20):
        grid = []
        for start, end in [(0, 600), (600, 1200), (1200, 1560), (1560, 1970), (1970, 2210)]:
            grid.extend(carry.local_grid(days[start:end], start, i))
        assert grid == days[i::20]
    assert carry.local_grid(days[1970:], 1970, 0)[0] == 1980
    with pytest.raises(ValueError):
        carry.local_grid(DAYS, 0, 20)
    assert carry.month_ends([date(2025, 1, 31), A, B]) == [0, 2]


def test_cross_boundary_pending_buy_blocked_exit_retry_and_peak_match_unsplit():
    weights = {A: {S: D(".1")}, B: {}, F: {S: D(".10")}}
    with duckdb.connect() as con:
        data = market(con, {}, block=True)
        reference, _ = locked.run(con, DAYS, data, weights, "base", guard=True)
        row, state = sliced(con, data, weights)
    for k in (
        "total", "peak_loss", "drawdown", "costs", "reasons", "origins", "average_names",
        "orders_sha256", "trades_sha256", "decisions_sha256", "equity_sha256", "exposure",
    ):
        assert row[k] == reference[k]
    assert [t.trade_date for t in state.book.trades] == [B, E]
    assert state.book.budgets[-1][2] < 1 and row["boundaries"][-1]["pending"] == 1
    assert row["month_ends"] == [reference["final"]]
    assert row["boundaries"][0]["cash"] == small.CASH


def test_estimated_credits_cannot_override_strict_failure():
    event = ExDateEvent(D(0), D("0.001"), "bonus_share", share_components_checked=True)
    with duckdb.connect() as con:
        data = market(con, {C: {S: event}})
        weights = {A: {S: D(".10")}}
        row, blocked = sliced(con, data, weights)
        assert "fractional" in row["blocked"] and "total" not in row and not row["adjustments"]
        assert len(blocked.book.daily) == 2 and len(blocked.book.trades) == 1
        other, _ = sliced(con, data, weights, "decline_floor")
        assert other["adjustments"][0]["added"] == 0 and "total" in other
        assert blocked.failure and "total" not in row


def test_account_can_stay_in_cash_and_can_have_no_fills():
    with duckdb.connect() as con:
        data = market(con, {})
        row, _ = sliced(con, data, {A: {}, F: {}})
        assert row["zero_budget"] == 2 and row["total"] == row["drawdown"] == 0
        missed, _ = sliced(con, data, {A: {S: D(".01")}})
        assert missed["blocked"] == "no fills" and "total" not in missed
        with pytest.raises(ValueError, match="execution drift"):
            carry.Account("base").apply(con, data, [A], {A: {}}, False, {"total": "1"})


def test_quote_envelope_keeps_residuals_and_unfilled_orders():
    state = carry.Account("base")
    b = state.book
    b.positions.update({S: 55, NAMES[6]: 0})
    b.pending[NAMES[1]] = object()
    b.retry_sells[NAMES[2]] = 0
    b.deferred_buys[NAMES[3]] = 100
    needed = carry.needed({C: {NAMES[4]: D(".01")}}, [C], [state])
    assert [s.symbol for s in needed] == NAMES[:5]
    assert all(not s.target_weight for s in needed)


def test_all_schedules_must_match_original_per_offset():
    rows = [(str(d), {"original20": [[], None], "retain8": [NAMES, ".1"]}) for d in DAYS]
    anchors = []
    for i in range(21):
        grid = DAYS[i::20]
        anchors.append(dict(offset=i, weights_sha256={
            k: carry.replay.digest([(d, {} if not w else dict.fromkeys(NAMES, w)) for d in grid])
            for k, w in {
                "original20": D(), "retain8": D(".1"), "fixed30": D(".30")/8,
                "fixed50": D(".50")/8, "fixed100": D(1)/8,
            }.items()
        }))
    assert carry.restore(DAYS, rows, anchors)["fixed50"][A][S] == D("0.0625")
    rows[3][1]["retain8"][1] = ".11"
    with pytest.raises(ValueError, match="changed frozen weights"):
        carry.restore(DAYS, rows, anchors)
    with pytest.raises(ValueError, match="missing frozen dates"):
        carry.restore(DAYS, rows[:-1], anchors)


def test_suspension_does_not_remove_the_previous_executable_mark_or_extend_it():
    day0 = date(2024, 9, 1)
    grid = [day0+timedelta(days=i) for i in range(12)]
    g = [grid[0], grid[1], *grid[8:]]
    prior_quote = Row(close=D("10.25"))
    raw = {(S, grid[0]): prior_quote, (S, grid[1]): prior_quote, (S, grid[11]): Row(close=D(9))}
    hist = small.replay.ReplayInputs(raw, {S: g}, {}, {}, {}, None)
    part = small.replay.ReplayInputs(
        {(S, grid[11]): raw[S, grid[11]]}, {S: g[2:]}, {}, {}, {}, None,
    )
    tails = carry.remember_tails(hist, {S: 100}, grid[:4], {})
    tails = carry.remember_tails(hist, {S: 100}, grid[4:8], tails)
    merged = carry.with_tails(part, grid[8:], tails)
    assert merged.marks == small.replay.frozen_marks(raw, {S: g}, set())
    assert set(merged.marks) == {(S, grid[8]), (S, grid[9])}
    assert not part.marks and merged.quotes is part.quotes
    assert merged.marks[S, grid[8]].is_suspended
    assert not carry.remember_tails(hist, {S: 0}, grid[4:8], tails)
    # The last tradable date was itself missing. One more mark at most, none after an action.
    tails[S][-1] = (grid[1], None, False)
    assert set(carry.with_tails(part, grid[8:], tails).marks) == {(S, grid[8])}
    tails[S][-1] = (grid[1], None, True)
    assert not carry.with_tails(part, grid[8:], tails).marks
    part.events[grid[8]] = {S: object()}
    tails[S][-1] = (grid[1], prior_quote, False)
    assert not carry.with_tails(part, grid[8:], tails).marks


def test_status_proof_is_order_independent_but_binds_coverage_states_and_batches():
    with duckdb.connect() as con:
        market(con, {})
        proof = carry.status_digest(con, DAYS)
        con.execute("""
            CREATE OR REPLACE TABLE control.market.security_status_event AS
            SELECT * FROM control.market.security_status_event ORDER BY trade_date DESC
        """)
        assert carry.status_digest(con, DAYS) == proof
        for field, value in (("status", "suspended"), ("batch_id", 2), ("source_name", "vendor2")):
            con.execute(f"""
                UPDATE control.market.security_status_event SET {field}=? WHERE trade_date=?
            """, [value, A])
            changed = carry.status_digest(con, DAYS)
            assert changed != proof
            proof = changed
        with pytest.raises(ValueError, match="missing"):
            carry.status_digest(con, DAYS+[F+timedelta(days=1)])
