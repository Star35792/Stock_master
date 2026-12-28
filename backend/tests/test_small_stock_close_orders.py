from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest.stock_scenario import ExDateEvent
from scripts.research import (
    challenge_small_stock_budget as flex,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

DAYS = [date(2025, 2, 10)+timedelta(days=i) for i in range(5)]
A, B, C, E, F = DAYS
NAMES = [f"60000{i}.SH" for i in range(1, 10)]
S = NAMES[0]


def example(weights, *, count=1, changes=None, events=None, price=10, **kwargs):
    symbols = NAMES[:count]
    quotes = {
        (s, d): Row(
            symbol=s, trade_date=d, security_type="stock", adjust_type="none",
            open=D(price), close=D(price), limit_up=D(price)*D("1.1"), limit_down=D(price)*D("0.9"),
            pre_close=D(price), is_suspended=False, special_treatment_status="normal",
            quality_status="trusted", is_suspect=False,
        ) for s in symbols for d in DAYS
    }
    for k, update in (changes or {}).items():
        vars(quotes[k]).update(update)
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
        con.execute("""
            CREATE TABLE panel AS
            SELECT * FROM (SELECT unnest(?) symbol) CROSS JOIN (SELECT unnest(?) trade_date)
        """, [symbols, DAYS])
        con.execute("""
            CREATE TABLE control.market.security_status_event AS
            SELECT *, 'normal' status, 'vendor' source_name, 1 batch_id FROM panel
        """)
        dates = dict.fromkeys(symbols, DAYS)
        audit = small.StatusAudit(con, dates, events or {}, D(2), stored_quotes=quotes)
        inputs = small.replay.ReplayInputs(
            quotes, dates, {}, events or {}, {d: {s: s for s in symbols} for d in DAYS}, audit,
        )
        inferred = audit.with_adjacent_closes(quotes, events or {}, DAYS)
        return locked.run(con, DAYS, (inputs, inferred), weights, "base", **kwargs)


def test_all_cash_zero_lot_and_rejections_are_separate():
    row, result = example({A: {}, E: {}})
    assert result and row["all_cash"] and row["flat_days"] == 5
    assert row["total"] == row["drawdown"] == 0 and row["zero_budget"] == 2
    row, result = example({A: {S: D("0.01")}})
    assert not result and not row["all_cash"] and row["reasons"]["rounded_zero"] == 1
    assert row["blocked"] == "no fills" and "total" not in row
    row, result = example({A: {S: D("0.1")}}, changes={(S, B): {"limit_up": D("10.50")}})
    assert not result and row["orders"] == 1 and "drawdown" not in row
    assert row["reasons"]["buy:order_limit_outside_band"] == 1


def test_opening_prices_cannot_resize_the_prior_batch():
    low, high = [
        example({A: {S: D("0.1")}}, changes={(S, B): {"open": D(price)}})
        for price in ("9.10", "10.90")
    ]
    assert low[0]["orders_sha256"] == high[0]["orders_sha256"]
    assert low[1].trades[0].quantity == high[1].trades[0].quantity == 500
    assert low[0]["final"] > high[0]["final"]
    row, result = example(
        {A: {S: D("0.1")}}, changes={(S, B): {"limit_up": D(12), "open": D("11.10")}},
    )
    assert not result and row["reasons"]["buy:outside_limit"] == 1


def test_terminal_signal_cannot_trade_and_blocked_sales_retry_the_next_day():
    plan = {A: {S: D("0.1")}, B: {}, F: {S: D("0.1")}}
    row, result = example(plan, changes={(S, C): {"limit_down": D("9.50")}})
    assert [(t.signal_date, t.trade_date) for t in result.trades] == [(A, B), (C, E)]
    assert row["reasons"]["sell:order_limit_outside_band"] == 1
    assert row["pending"] == 1 and row["orders"] == 4
    row, result = example({**plan, C: {S: D("0.12")}}, changes={(S, C): {"open": D(9)}})
    assert row["reasons"]["superseded"] == 1 and all(t.side != "sell" for t in result.trades)


@pytest.mark.parametrize(("price", "buy"), [(25, True), (24, False)])
def test_fee_sensitivity_checks_buys_only_and_keeps_exact_boundary(price, buy):
    row, result = example({A: {S: D("0.06")}, B: {}}, floor=flex.FLOOR, price=price)
    if buy:
        assert [t.side for t in result.trades] == ["buy", "sell"]
        assert row["costs"]["commission"] == 10
    else:
        assert not result and row["reasons"]["below_ticket"] == 1


def test_drawdown_multiplier_reacts_to_current_loss_and_new_high():
    b = locked.Book(small.Costs("base"), None)
    b.daily = [Row(trade_date=A, total_equity=D(45000))]
    b.allocate(A, None, {}, True)
    assert b.budgets[-1][2:] == (D("0.5"), D("0.10"))
    b.daily.append(Row(trade_date=B, total_equity=D(50000)))
    b.allocate(B, None, {}, True)
    assert b.budgets[-1][2:] == (1, 0)
    with pytest.raises(ValueError, match="invalid weight"):
        b.allocate(B, None, {S: D("1.2")}, True)


def test_post_grant_exit_is_refrozen_and_partial_sale_is_cancelled():
    bonus = {C: {S: ExDateEvent(D(), D("0.1"), "bonus_share", share_components_checked=True)}}
    row, result = example({A: {S: D("0.10")}, B: {}}, events=bonus)
    assert row["reasons"]["sell:corporate_action"] == 1
    assert [t.quantity for t in result.trades] == [500, 550]
    assert result.trades[-1].signal_date == C and result.trades[-1].trade_date == E
    row, result = example({A: {S: D("0.1")}, B: {S: D("0.05")}}, events=bonus)
    assert row["reasons"]["cancel_after_share_change"] == 1 and len(result.trades) == 1


def test_missing_ex_quote_and_rights_block_only_exposed_accounts():
    for suspended, reason in ((True, "missing ex-date quote"), (False, "unsupported held")):
        row, result = example(
            {A: {S: D("0.1")}}, events={C: {S: ExDateEvent(D(), D(), "unsupported")}},
            changes={(S, C): {"is_suspended": suspended}},
        )
        assert not result and reason in row["blocked"] and "total" not in row


def test_morning_sales_do_not_fund_buys_or_retry_forever():
    first = dict.fromkeys(NAMES[:8], D("0.125"))
    second = dict.fromkeys(NAMES[1:], D("0.125"))
    row, result = example({A: first, B: second}, count=9, price=11)
    assert all(t.cash_after >= 0 for t in result.trades)
    assert row["reasons"]["defer"] >= 1
    assert all(t.trade_date >= E for t in result.trades if t.symbol == NAMES[-1])
    assert any(t.symbol == NAMES[-1] for t in result.trades)
    row, result = example(
        {A: first, B: second}, count=9, price=11, changes={(S, C): {"open": D("9.9")}},
    )
    assert not any(t.symbol == NAMES[-1] for t in result.trades)
    assert row["reasons"]["no_capacity"] >= 1
    assert any(t.symbol == S and t.trade_date == E for t in result.trades)


def test_breadth_is_full_panel_and_takes_only_known_closes():
    names = {A: dict.fromkeys(NAMES[:8], D("0.125"))}
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel AS SELECT unnest(?) symbol, ? trade_date,
            0.1::DECIMAL(8,3) momentum_20, -0.1::DECIMAL(8,3) momentum_60
        """, [NAMES, A])
        con.execute("UPDATE panel SET momentum_60=NULL WHERE symbol=?", [S])
        con.execute("UPDATE panel SET momentum_60=0.1 WHERE symbol=?", [NAMES[-1]])
        before = flex.observations(con, names)
        con.execute("INSERT INTO panel SELECT symbol, ?, 1,1 FROM panel", [B])
        assert flex.observations(con, names) == before
        assert before[A]["breadth"] == D(9)/16 and before[A]["missing"] == 1
        assert flex.schedule("trend", names, before)[A] == dict.fromkeys(NAMES[1:8], D(9)/256)
        assert sum(flex.schedule("fixed100", names, before)[A].values()) == 1
        assert sum(flex.schedule("fixed30", names, before)[A].values()) == D("0.30")
        with pytest.raises(ValueError, match="unknown budget"):
            flex.schedule("future", names, before)
