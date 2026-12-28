from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    freeze_main_board as ranks,
    main_board_account as account,
    main_board_eligibility as scope,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

DAYS = [date(2025, 2, 10) + timedelta(days=i) for i in range(5)]
A, B, C, E, F = DAYS
S = "600001.SH"
WEIGHT = D("0.1")


def simulated(
    weights, *, statuses=None, prices=None, mode="base", events=None, price=10, symbol=S,
    suspended=frozenset(), split=None, delisted=None, high=None, factory=account.Account,
):
    pool = scope.Universe({symbol: scope.Listing(
        symbol, symbol[:6], symbol[-2:], "stock", "CNY", date(2005, 1, 1), delisted,
    )}, "")
    quotes = {
        (symbol, d): Row(
            symbol=symbol, trade_date=d, security_type="stock", adjust_type="none",
            source_name="fixture",
            open=D((prices or {}).get(d, price)), close=D(price), pre_close=D(price),
            limit_up=D(price)*D("1.1"), limit_down=D(price)*D("0.9"), is_suspended=False,
            high=high or D(price)*D("1.1"), low=D(price)*D("0.9"),
            special_treatment_status=None, quality_status="trusted", is_suspect=False,
        ) for d in DAYS if d not in suspended
    }
    dates = {symbol: [d for d in DAYS if d not in suspended]}
    state = factory(mode, pool)
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
        con.execute("""
            CREATE TABLE panel AS SELECT ? AS symbol, unnest(?) AS trade_date
        """, [symbol, dates[symbol]])
        con.execute("""
            CREATE TABLE security AS SELECT ? symbol, DATE '2005-01-01' list_date,
                   ?::DATE delist_date
        """, [symbol, delisted])
        con.execute("""
            CREATE TABLE control.market.security_status_event AS
            SELECT *, 'normal' status, 'fixture' source_name, 1 batch_id FROM panel
        """)
        for d, status in (statuses or {}).items():
            con.execute("""
                UPDATE control.market.security_status_event SET status=? WHERE trade_date=?
            """, [status, d])
        audit = small.StatusAudit(con, dates, events or {}, D(), stored_quotes=quotes)
        inputs = replay.ReplayInputs(
            quotes, dates, {}, events or {}, {d: {symbol: "bank"} for d in DAYS}, audit,
            frozenset((symbol, d) for d in suspended),
        )
        for days in ([DAYS[:split], DAYS[split:]] if split else [DAYS]):
            part = {d: weights[d] for d in days if d in weights}
            state.apply(con, (inputs, audit), days, part, False)
    return state, state.summary(DAYS, sorted(weights), [4])


def test_research_cash_reserve_is_local_and_cannot_spill_into_prior_studies():
    original = locked.Book(small.Costs("base"), None)
    new = account.Account("base", scope.Universe({}, "")).book
    assert original.settings == small.SETTINGS
    assert original.settings["cash_reserve_rate"] == D("0.05")
    assert new.settings["cash_reserve_rate"] == 0
    new.settings["max_symbol_weight"] = D("0.1")
    assert small.SETTINGS["max_symbol_weight"] == account.SETTINGS["max_symbol_weight"] == D("0.2")


def test_block_nonrepresentable_spread_before_lot_rounding():
    # 49,908 / 12 / 41.59 is exactly 100 shares. Decimal residue can drop the last lot.
    rows = [("A", 1), ("B", 1), ("C", 0)]
    arms = ranks.allocate(rows, ranks.select(rows, ()))
    with pytest.raises(ValueError, match="uniformly"):
        account.verify_spread(arms["spread"], arms["trend"])
    account.verify_spread({}, {})
    account.verify_spread({"A": D("0.0625"), "B": D("0.0625")}, {"A": D("0.125")})


@pytest.mark.parametrize("status", ["st", "star_st", None, "unknown", "suspended", "delisted"])
def test_normal_at_close_is_insufficient_for_a_purchase_at_the_open(status):
    state, row = simulated({A: {S: WEIGHT}}, statuses={B: status}, split=1)
    assert row["blocked"] == "no fills"
    assert row["audit"]["refused_open"] == 1 and row["audit"]["buy_orders"] == 1
    assert row["trades"] == 0 and state.book.cash == small.CASH and "total" not in row


def test_invalid_signal_cannot_pass_even_when_execution_day_would_be_normal():
    with pytest.raises(ValueError, match="unauthorized"):
        simulated({A: {S: WEIGHT}}, statuses={A: "st"})
    with pytest.raises(ValueError, match="unauthorized"):
        simulated({A: {"300001.SZ": WEIGHT}}, symbol="300001.SZ")
    with pytest.raises(ValueError, match="unauthorized"):
        simulated({A: {S: WEIGHT}}, delisted=A)
    _, row = simulated({A: {S: WEIGHT}}, delisted=B)
    assert row["blocked"] == "no fills" and row["audit"]["refused_open"] == 1


def test_deferred_purchase_rechecked_and_held_stock_does_not_disappear():
    s = scope.Listing(S, S[:6], "SH", "stock", "CNY", A, None)
    b = account.Account("base", scope.Universe({S: s}, "")).book
    b.policy = Row(status={(S, B): "st"})
    b.deferred_buys[S] = 300
    b.daily = [Row(total_equity=small.CASH, trade_date=B)]
    b.next_close(B, Row(events={}, industries={B: {}}))
    assert not b.orders and not b.deferred_buys and b.audit["refused_deferred"] == 1
    state, row = simulated(
        {A: {S: WEIGHT}, B: {}}, statuses={E: "st", F: "st"}, suspended={C}, split=2,
    )
    assert row["audit"]["held_suspended"] == row["audit"]["sell_st"] == 1
    assert [(t.trade_date, t.side) for t in state.book.trades] == [(B, "buy"), (F, "sell")]
    assert row["audit"]["held_st"] == 1 and state.book.trades[-1].signal_date == E
    assert row["audit"]["buy_normal"] == 1 and row["audit"]["buy_SH"] == 1


def test_cash_and_rounding_rejections_and_final_orders_are_different():
    _, cash = simulated({A: {}, B: {}})
    _, rejected = simulated({A: {S: WEIGHT}}, price=51)
    _, last = simulated({F: {S: WEIGHT}})
    assert cash["flat_days"] == 5 and cash["total"] == cash["drawdown"] == 0
    assert cash["zero_budget"] == 2
    assert rejected["blocked"] == last["blocked"] == "no fills"
    assert rejected["reasons"]["rounded_zero"] == 1 and last["pending"] == 1
    assert "total" not in rejected and "drawdown" not in last


def test_same_shares_next_open_and_explicit_fee_stress():
    plan = {A: {S: WEIGHT}, B: {}, F: {S: WEIGHT}}
    state, row = simulated(plan, split=1)
    high, stress = simulated(plan, mode="stress", prices={B: "10.90"})
    assert [t.quantity for t in state.book.trades] == [t.quantity for t in high.book.trades]
    assert [t.fill_price for t in high.book.trades] == [D("10.90"), D(10)]
    assert row["trades"] == 2 and row["pending"] == 1 and row["orders"] == 3
    assert row["costs"]["commission"] == stress["costs"]["commission"] == 10
    assert row["costs"]["impact"] == 15 and stress["costs"]["impact"] == D("52.25")
    assert row["costs"]["friction"] == D("27.60") == small.CASH-row["final"]
    assert stress["costs"]["exchange_fee"] > 0 and row["costs"]["exchange_fee"] == 0


def test_unsettled_rights_do_not_produce_a_terminal_return():
    event = ExDateEvent(D(), D(), "unsupported")
    _, row = simulated({A: {S: WEIGHT}}, events={C: {S: event}})
    assert row["blocked"] and "total" not in row and row["trades"] == 1


def test_invalid_high_is_caught_after_execution_and_end_of_lifetime_stops_account():
    with pytest.raises(ValueError, match="observed opening"):
        simulated({A: {S: WEIGHT}}, high=D("9.99"))
    _, row = simulated({A: {S: WEIGHT}, B: {}}, delisted=C)
    assert row["blocked"].startswith("held outside main-board lifetime")
    assert row["trades"] == row["audit"]["buy_normal"] == 1 and "total" not in row
