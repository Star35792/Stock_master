from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest import TargetWeightSignal
from scripts.research import (
    compare_small_stock_accounts as comparison,
    small_stock_account as small,
)

DAYS = [date(2025, 2, 10)+timedelta(days=i) for i in range(3)]
SYMBOL = "600001.SH"


def example(symbol=SYMBOL, price=10, upper=None, weights=("0.05",)*3, mode="base"):
    calendar = {symbol: DAYS}
    bars = {
        (symbol, d): Row(
            symbol=symbol, trade_date=d, security_type="stock", adjust_type="none",
            open=D(price), close=D(price), limit_up=D(upper or price+1), limit_down=D(price-1),
            pre_close=D(price), is_suspended=False, special_treatment_status="normal",
            quality_status="trusted", is_suspect=False,
        ) for d in DAYS
    }
    signals = [TargetWeightSignal(d, symbol, D(w)) for d, w in zip(DAYS, weights, strict=False)]
    with duckdb.connect() as con:
        con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
        con.execute("""
            CREATE TABLE control.market.security_status_event AS
            SELECT ? symbol, unnest(?) trade_date, 'normal' status, 'vendor' source_name, 1 batch_id
        """, [symbol, DAYS])
        con.execute("CREATE TABLE panel AS SELECT ? symbol, unnest(?) trade_date", [symbol, DAYS])
        audit = small.StatusAudit(con, calendar, {}, D(2), stored_quotes=bars)
        inputs = small.replay.ReplayInputs(
            bars, calendar, {}, {}, {d: {symbol: "one"} for d in DAYS}, audit,
        )
        inferred = audit.with_adjacent_closes(bars, {}, DAYS)
        return small.simulate(con, signals, DAYS, (inputs, inferred), mode)


def test_initial_capital_and_real_orders_are_distinct_from_target_holdings():
    row, result = example()
    assert result.initial_cash == 50000
    assert result.trades[0].quantity == 200 and result.trades[0].trade_date == DAYS[1]
    assert result.trades[0].cash_after == D("47994.58")
    assert row["final"] == D("49994.58") and row["costs"]["commission"] == 5
    assert row["costs"]["minimum_count"] == 1
    assert row["outcomes"] == {"buy": 1, "held_no_change": 1, "no_open": 1}
    assert row["trades"] == 1 and row["target_held_at_close"] == 2
    assert row["positive_targets"] == 3 and row["assessed"] == 2


@pytest.mark.parametrize(("scenario", "expected"), [
    ("base", "11.84"), ("unbundled", "12.06"), ("stress", "15.26"), ("stored", "11.84"),
])
def test_round_trip_costs_in_cash_and_fill_not_double_counted(scenario, expected):
    row, result = example(weights=("0.05", "0"), mode=scenario)
    assert row["costs"]["minimum_count"] == 2
    assert row["costs"]["commission"] == 10 and row["costs"]["stamp_duty"] == 1
    assert result.final_equity == D(50000) - D(expected)
    assert -row["pnl"] == row["costs"]["friction"] == D(expected)
    assert [t.side for t in result.trades] == ["buy", "sell"]


def test_no_trade_exposes_lots_star_and_price_rejections_but_no_return():
    row, result = example(price=28)
    assert result is None and row["blocked"] == "no fills" and "total" not in row
    assert row["outcomes"] == {"sub_lot": 2, "no_open": 1}
    assert row["rounded_zero"] == 2 and row["trades"] == 0
    assert row["costs"]["friction"] == 0 and row["traded_sessions"] == 0
    for symbol, price, upper, reason in (
        ("688001.SH", 15, None, "research:star_minimum_quantity"),
        (SYMBOL, 10, 10, "limits:upper"),
    ):
        row, result = example(symbol, price, upper)
        assert result is None and row["blocked_attempts"] == {reason: 2}
        assert row["outcomes"] == {"unfilled_after_block": 2, "no_open": 1}


def test_only_ordinary_a_share_boards_and_explicit_cost_scenarios():
    assert small.main_board("004001.SZ")
    assert not small.main_board("688001.SH") and not small.main_board("300001.SZ")
    for code in ("001100.SZ", "200002.SZ", "900001.SH", "689009.SH", "920001.BJ"):
        assert not small.main_board(code)
        with pytest.raises(ValueError, match="non-A-share"):
            small.inputs_for(None, [TargetWeightSignal(DAYS[0], code, D(1))], DAYS)
    with pytest.raises(ValueError, match="unexpected"):
        small.Costs("free")


def test_trade_date_changes_transfer_and_stamp_duty_and_respects_minimum():
    def fee(day, side="sell", quantity=1000, kind="stock"):
        return small.Costs("base").apply(
            side=side, symbol=SYMBOL, security_type=kind, trade_date=day,
            reference_price=D("10"), quantity=quantity,
        )

    assert fee(date(2022, 4, 28)).transfer_fee == D("0.20")
    assert fee(date(2022, 4, 29)).transfer_fee == D("0.10")
    assert fee(date(2023, 8, 25)).stamp_duty == D("10.00")
    assert fee(date(2023, 8, 28)).stamp_duty == D("5.00")
    assert fee(DAYS[1], "buy").stamp_duty == 0
    assert fee(DAYS[1], "buy", 4000).commission == 6
    assert fee(DAYS[1], "buy", 100).commission == fee(DAYS[1], "sell", 100).commission == 5
    with pytest.raises(ValueError, match="unsupported"):
        fee(DAYS[1], kind="etf")


def test_non_a_share_slots_left_as_cash_without_replacing_or_resizing_other_names():
    signals = [TargetWeightSignal(DAYS[0], s, D("0.05")) for s in (SYMBOL, "920000.BJ")]
    signals.append(TargetWeightSignal(DAYS[1], "920000.BJ", D(0)))
    allowed, excluded = comparison.eligible_signals(signals)
    assert allowed == signals[:1] and allowed[0].target_weight == D("0.05")
    assert excluded["excluded_symbols"] == ["920000.BJ"]
    assert excluded["excluded_targets"] == excluded["excluded_exits"] == 1
    assert len(signals) == 3


def test_drawdown_uses_peak_and_right_censors_an_unrecovered_account():
    points = [
        Row(trade_date=d, total_equity=D(v)) for d, v in zip(DAYS, [120, 90, 125], strict=True)
    ]
    loss = small.drawdown_path(points, D(100))
    assert loss["drawdown"] == D("-0.25") and loss["peak_loss"] == 30
    assert loss["peak"] == DAYS[0] and loss["trough"] == DAYS[1] and loss["recovery"] == DAYS[2]
    points[-1].total_equity = D(115)
    loss = small.drawdown_path(points, D(100))
    assert loss["recovery"] is None and loss["unresolved_sessions"] == 1
