from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.backtest import (
    AShareCostFeeModel,
    DailyEventBacktestEngine,
    TargetWeightSignal,
    TradabilityCheck,
)
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import ENGINE_VERSION, ResearchOpeningOrderPolicy


def _bar(trade_date: date, symbol: str, open_: str, close: str) -> SimpleNamespace:
    return SimpleNamespace(
        trade_date=trade_date,
        symbol=symbol,
        open=Decimal(open_),
        close=Decimal(close),
    )


def _calendar(*symbols: str) -> dict[str, list[date]]:
    return {
        symbol: [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 3)]
        for symbol in symbols
    }


def _opening_bar(day: date, symbol: str, open_price: str, close_price: str) -> SimpleNamespace:
    bar = _bar(day, symbol, open_price, close_price)
    bar.adjust_type = "none"
    return bar


def test_frozen_auction_orders_are_invariant_to_future_open() -> None:
    calendar = _calendar("AAA")
    first, fill_day, end = calendar["AAA"]
    engine = DailyEventBacktestEngine(initial_cash=Decimal(100_000))

    def replay(open_price: str):
        return engine.run(
            bars=[_opening_bar(first, "AAA", "10", "10"),
                  _opening_bar(fill_day, "AAA", open_price, open_price),
                  _opening_bar(end, "AAA", "10", "10")],
            signals=[TargetWeightSignal(first, "AAA", Decimal("0.5"))],
            execution_calendar=calendar, research_opening_orders=ResearchOpeningOrderPolicy(),
        )

    first_open, higher_open, gap_up = map(replay, ("10", "10.50", "11.01"))
    assert first_open.frozen_opening_orders == higher_open.frozen_opening_orders
    assert first_open.frozen_opening_orders == gap_up.frozen_opening_orders
    assert first_open.frozen_opening_orders[0].buy_price_ceiling == Decimal(11)
    assert first_open.trades[0].quantity == higher_open.trades[0].quantity == 5000
    assert not gap_up.trades
    assert gap_up.execution_events[0].reason == "modeled fill exceeds frozen buy ceiling"


def test_frozen_etf_buy_ceiling_uses_its_price_tick() -> None:
    calendar = _calendar("AAA")
    first, _, _ = calendar["AAA"]
    result = DailyEventBacktestEngine(initial_cash=Decimal(100_000)).run(
        bars=[_opening_bar(day, "AAA", "4.005", "4.005") for day in calendar["AAA"]],
        signals=[TargetWeightSignal(first, "AAA", Decimal("0.5"))],
        execution_calendar=calendar,
        research_opening_orders=ResearchOpeningOrderPolicy(price_tick=Decimal("0.001")),
    )
    assert result.frozen_opening_orders[0].buy_price_ceiling == Decimal("4.405")


def test_frozen_buy_cannot_use_same_auction_sell_proceeds() -> None:
    calendar = _calendar("AAA", "BBB")
    first, second, third = calendar["AAA"]
    bars = [
        _opening_bar(day, symbol, open_price, close_price)
        for day in calendar["AAA"]
        for symbol, open_price, close_price in (
            ("AAA", "10" if day == first else "11", "10" if day == first else "11"),
            ("BBB", "10", "10"),
        )
    ]
    signals = [
        TargetWeightSignal(first, "AAA", Decimal(1)),
        TargetWeightSignal(second, "AAA", Decimal(0)),
        TargetWeightSignal(second, "BBB", Decimal(1)),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(1100), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    previous = engine.run(bars=bars, signals=signals, execution_calendar=calendar)
    frozen = engine.run(
        bars=bars, signals=signals, execution_calendar=calendar,
        research_opening_orders=ResearchOpeningOrderPolicy(),
    )
    assert [(row.symbol, row.side, row.quantity) for row in frozen.trades] == [
        ("AAA", "buy", 100), ("AAA", "sell", 100),
    ]
    assert len(previous.trades) == 3 and previous.trades[-1].trade_date == third
    assert previous.trades[-1].symbol == "BBB"
    assert frozen.frozen_opening_orders[-1].quantity_delta == 0
    assert frozen.final_equity == 1100


def test_cash_floor_sizes_new_buys_against_the_observed_peak_before_open() -> None:
    days = [date(2026, 7, n) for n in (1, 2, 3, 6, 7)]
    signals = [
        TargetWeightSignal(days[0], "AAA", Decimal("0.25")),
        TargetWeightSignal(days[3], "AAA", Decimal("0.40")),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    policy = ResearchOpeningOrderPolicy(
        price_tick=Decimal("0.001"), cash_floor_peak_fraction=Decimal("0.70"),
    )
    for next_open in ("3.99", "4.70"):
        bars = [
            _opening_bar(day, "AAA", opened, close)
            for day, opened, close in zip(
                days, ("4", "4", "4.4", "4.84", next_open),
                ("4", "4.4", "4.84", "4.36", "4.36"), strict=True,
            )
        ]
        result = engine.run(
            bars=bars, signals=signals, execution_calendar={"AAA": days},
            research_opening_orders=policy,
        )
        assert result.frozen_opening_orders[-1].quantity_delta == 300
        assert result.trades[-1].quantity == 300
        assert result.trades[-1].cash_after >= Decimal("73645.60")


def test_older_frozen_buy_is_rejected_after_the_known_peak_rises() -> None:
    first, second, third, fourth = [date(2026, 7, n) for n in (1, 2, 3, 6)]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    result = engine.run(
        bars=[
            *[_opening_bar(day, "AAA", price, price) for day, price in
              ((first, "10"), (second, "10"), (third, "14"), (fourth, "14"))],
            _opening_bar(second, "BBB", "10", "10"),
            _opening_bar(fourth, "BBB", "10", "10"),
        ],
        signals=[TargetWeightSignal(first, "AAA", Decimal("0.20")),
                 TargetWeightSignal(second, "BBB", Decimal("0.10"))],
        execution_calendar={"AAA": [first, second, third, fourth], "BBB": [second, fourth]},
        research_opening_orders=ResearchOpeningOrderPolicy(cash_floor_peak_fraction=Decimal("0.70")),
    )
    assert result.frozen_opening_orders[-1].quantity_delta == 900
    assert [trade.symbol for trade in result.trades] == ["AAA"]
    assert result.execution_events[-1].trade_date == fourth
    assert result.execution_events[-1].side == "buy"


def test_cash_floor_exit_keeps_first_signal_and_size_through_blocked_openings() -> None:
    days = [date(2026, 7, n) for n in (1, 2, 3, 6, 7, 8, 9)]
    bars = [
        _opening_bar(day, "AAA", opened, close)
        for day, opened, close in zip(
            days, ("4", "4", "4.4", "4.84", "5.10", "5.00", "4.80"),
            ("4", "4.4", "4.84", "5.324", "5.10", "5.00", "4.80"), strict=True,
        )
    ]
    signals = [TargetWeightSignal(days[0], "AAA", Decimal("0.25")),
               TargetWeightSignal(days[4], "AAA", Decimal("0.25"))]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    policy = ResearchOpeningOrderPolicy(
        cash_floor_peak_fraction=Decimal("0.70"), exit_below_cash_floor=True, sell_open_delay=2,
    )
    prefix = engine.run(
        bars=bars[:4], signals=signals[:1], execution_calendar={"AAA": days[:4]},
        research_opening_orders=policy,
    )
    assert [event.trigger_date for event in prefix.cash_floor_exits] == [days[3]]
    assert len(prefix.frozen_opening_orders) == 1

    cut_at_retry = engine.run(
        bars=bars[:5], signals=signals, execution_calendar={"AAA": days[:5]},
        research_opening_orders=policy,
    )
    assert cut_at_retry.cash_floor_exits == prefix.cash_floor_exits
    assert len(cut_at_retry.trades) == 1

    result = engine.run(
        bars=bars, signals=signals, execution_calendar={"AAA": days},
        research_opening_orders=policy,
    )
    assert result.cash_floor_exits == prefix.cash_floor_exits
    assert len(result.frozen_opening_orders) == 2
    sell = result.frozen_opening_orders[-1]
    assert (sell.signal_date, sell.execution_date, sell.quantity_delta) == (days[3], days[4], -6200)
    assert [event.trade_date for event in result.execution_events] == days[4:6]
    assert [(trade.signal_date, trade.trade_date, trade.quantity) for trade in result.trades
            if trade.side == "sell"] == [(days[3], days[6], 6200)]

    ordinary_exit_signals = [
        signals[0], TargetWeightSignal(days[2], "AAA", Decimal(0)), signals[1],
    ]
    promoted = engine.run(
        bars=bars, signals=ordinary_exit_signals,
        execution_calendar={"AAA": days}, research_opening_orders=policy,
    )
    promoted_dates = [(event.trigger_date, event.sell_signal_date)
                      for event in promoted.cash_floor_exits]
    assert promoted_dates == [(days[3], days[2])]
    assert [(trade.signal_date, trade.trade_date, trade.quantity) for trade in promoted.trades
            if trade.side == "sell"] == [(days[2], days[5], 6200)]
    final_open_failed = engine.run(
        bars=bars[:4], signals=ordinary_exit_signals[:2],
        execution_calendar={"AAA": days[:4]}, research_opening_orders=policy,
    )
    assert final_open_failed.cash_floor_exits == promoted.cash_floor_exits


def test_observed_close_can_plan_the_next_open_but_rejects_future_quotes() -> None:
    first, second, _ = _calendar("AAA")["AAA"]
    closed = _opening_bar(first, "AAA", "4", "4")
    future = _opening_bar(second, "AAA", "4.10", "4.10")
    engine = DailyEventBacktestEngine(initial_cash=Decimal(100_000))
    kwargs = {
        "signals": [TargetWeightSignal(first, "AAA", Decimal("0.10"))],
        "execution_calendar": {"AAA": [first, second]},
        "research_opening_orders": ResearchOpeningOrderPolicy(),
        "research_observed_through": first,
    }
    result = engine.run(bars=[closed], **kwargs)
    assert [point.trade_date for point in result.equity_curve] == [first]
    assert not result.trades
    pending, = result.closing_opening_orders[first]
    assert pending.order.signal_date == first
    assert pending.next_execution_date == second
    assert pending.order.quantity_delta == 2500
    with pytest.raises(ValueError, match="beyond the observed research close"):
        engine.run(bars=[closed, future], **kwargs)


def test_ordinary_exit_can_be_replaced_when_no_cash_floor_exit_has_triggered() -> None:
    days = [date(2026, 7, n) for n in (1, 2, 3, 6)]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    result = engine.run(
        bars=[_opening_bar(day, "AAA", "4", "4") for day in days],
        signals=[TargetWeightSignal(days[0], "AAA", Decimal("0.10")),
                 TargetWeightSignal(days[1], "AAA", Decimal(0)),
                 TargetWeightSignal(days[2], "AAA", Decimal("0.20"))],
        execution_calendar={"AAA": days},
        research_opening_orders=ResearchOpeningOrderPolicy(
            cash_floor_peak_fraction=Decimal("0.70"), exit_below_cash_floor=True,
            sell_open_delay=1,
        ),
    )
    assert result.cash_floor_exits == ()
    assert [(trade.trade_date, trade.side) for trade in result.trades] == [
        (days[1], "buy"), (days[3], "buy"),
    ]


def test_frozen_limit_evidence_gate_retries_sell_without_resizing() -> None:
    calendar = _calendar("AAA")
    first, second, third = calendar["AAA"]
    fourth = date(2026, 7, 6)
    calendar["AAA"].append(fourth)
    bars = [_opening_bar(day, "AAA", price, price) for day, price in zip(
        (first, second, third, fourth), ("10", "10", "14", "9.50"), strict=True,
    )]
    bars[1].limit_down, bars[1].limit_up = Decimal(9), Decimal(11)
    bars[3].limit_down, bars[3].limit_up = Decimal(9), Decimal(11)
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    ).run(
        bars=bars,
        signals=[TargetWeightSignal(first, "AAA", Decimal("0.5")),
                 TargetWeightSignal(second, "AAA", Decimal("0.25"))],
        execution_calendar=calendar,
        research_opening_orders=ResearchOpeningOrderPolicy(require_price_limits=True),
    )
    assert [(row.trade_date, row.side, row.quantity) for row in result.trades] == [
        (second, "buy", 5000), (fourth, "sell", 2500),
    ]
    assert result.execution_events[0].reason == "missing or invalid opening price limits"
    assert result.execution_events[0].next_execution_date == fourth


def test_frozen_auction_honors_suspension_even_with_a_permissive_policy() -> None:
    calendar = _calendar("AAA")
    first, second, _ = calendar["AAA"]
    bars = [_opening_bar(day, "AAA", "10", "10") for day in calendar["AAA"]]
    bars[1].is_suspended = True
    permissive = SimpleNamespace(check=lambda _: TradabilityCheck(True, True))
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(100_000), tradability_policy=permissive,
    ).run(
        bars=bars, signals=[TargetWeightSignal(first, "AAA", Decimal("0.5"))],
        execution_calendar=calendar, research_opening_orders=ResearchOpeningOrderPolicy(),
    )
    assert not result.trades
    assert result.execution_events[0].trade_date == second
    assert result.execution_events[0].reason == "security is suspended"


def test_frozen_sell_cannot_overdraw_cash_on_fee() -> None:
    calendar = _calendar("AAA")
    first, second, third = calendar["AAA"]
    fee_model = AShareCostFeeModel(
        commission_rate=Decimal(0), min_commission=Decimal(5),
        stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0),
        exchange_fee_rate=Decimal(0), slippage_bps=Decimal(0),
    )
    result = DailyEventBacktestEngine(initial_cash=Decimal(1105), fee_model=fee_model).run(
        bars=[_opening_bar(first, "AAA", "10", "10"),
              _opening_bar(second, "AAA", "11", "11"),
              _opening_bar(third, "AAA", "0.01", "0.01")],
        signals=[TargetWeightSignal(first, "AAA", Decimal(1)),
                 TargetWeightSignal(second, "AAA", Decimal(0))],
        execution_calendar=calendar, research_opening_orders=ResearchOpeningOrderPolicy(),
    )
    assert [(row.trade_date, row.side) for row in result.trades] == [(second, "buy")]
    assert result.equity_curve[-1].cash == 0
    assert result.execution_events[0].reason == "frozen sell proceeds and cash cannot cover fees"


def test_research_dividend_tracks_registration_exit_and_unpaid_receivable() -> None:
    days = _calendar("AAA")["AAA"]
    bars = [_bar(day, "AAA", price, price) for day, price in zip(
        days, ("10", "10", "9"), strict=True
    )]
    for bar in bars:
        bar.adjust_type = "none"
    payment = date(2026, 7, 6)
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(1000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    ).run(
        bars=bars,
        signals=[TargetWeightSignal(days[0], "AAA", Decimal(1)),
                 TargetWeightSignal(days[1], "AAA", Decimal(0))],
        execution_calendar={"AAA": days},
        research_cash_dividends=[
            ResearchCashDividend("AAA", days[1], days[2], payment, Decimal(1)),
        ],
        assumed_dividend_tax_rate=Decimal("0.20"),
    )
    assert [(trade.trade_date, trade.side) for trade in result.trades] == [
        (days[1], "buy"), (days[2], "sell"),
    ]
    accrual = result.research_dividends[0]
    assert (accrual.eligible_quantity, accrual.gross, accrual.assumed_tax) == (100, 100, 20)
    last = result.equity_curve[-1]
    assert (last.cash, last.market_value, last.dividend_receivable, last.total_equity) == (
        900, 0, 80, 980,
    )


def test_research_dividend_is_not_spendable_until_after_payment_day_fills() -> None:
    days = [*_calendar("AAA")["AAA"], date(2026, 7, 6)]
    bars = [
        _bar(day, symbol, price, price)
        for day in days
        for symbol, price in (("AAA", "10" if day < days[2] else "9"), ("BBB", "1"))
    ]
    for bar in bars:
        bar.adjust_type = "none"
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(1000), commission_rate=Decimal(0), slippage_bps=Decimal(0),
    ).run(
        bars=bars,
        signals=[TargetWeightSignal(days[0], "AAA", Decimal(1)),
                 TargetWeightSignal(days[1], "BBB", Decimal("0.1")),
                 TargetWeightSignal(days[2], "BBB", Decimal("0.1"))],
        execution_calendar={"AAA": days, "BBB": days},
        research_cash_dividends=[
            ResearchCashDividend("AAA", days[1], days[2], days[2], Decimal(1)),
        ],
    )
    assert [(trade.trade_date, trade.symbol, trade.quantity) for trade in result.trades] == [
        (days[1], "AAA", 100), (days[3], "BBB", 100),
    ]
    paid_day = result.equity_curve[2]
    assert (paid_day.cash, paid_day.dividend_receivable, paid_day.total_equity) == (100, 0, 1000)
    assert result.final_equity == 1000


@pytest.mark.parametrize("cash,expected_quantity", [
    ("10000", 900), ("10005", 1000), ("1004", 0), ("1005", 100),
    ("10004.999999", 900), ("1004.999999", 0),
])
def test_affordable_quantity_charges_minimum_commission_once_per_order(
    cash, expected_quantity,
) -> None:
    fee_model = AShareCostFeeModel(
        commission_rate=Decimal("0"), min_commission=Decimal("5"),
        stamp_duty_rate=Decimal("0"), transfer_fee_rate=Decimal("0"),
        exchange_fee_rate=Decimal("0"), slippage_bps=Decimal("0"),
    )
    result = DailyEventBacktestEngine(initial_cash=Decimal(cash), fee_model=fee_model).run(
        bars=[_bar(day, "AAA", "10", "10") for day in _calendar("AAA")["AAA"]],
        signals=[TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1"))],
        execution_calendar=_calendar("AAA"),
    )
    assert sum(trade.quantity for trade in result.trades) == expected_quantity
    assert all(snapshot.cash >= 0 for snapshot in result.equity_curve)


def test_full_buy_uses_one_fee_quote_and_frozen_auction_reprices_at_open():
    days = _calendar("AAA")["AAA"]
    inputs = dict(
        bars=[_opening_bar(d, "AAA", "10", "10") for d in days],
        signals=[TargetWeightSignal(days[0], "AAA", Decimal("0.5"))],
        execution_calendar={"AAA": days},
    )
    fee_model = Mock(wraps=AShareCostFeeModel())
    engine = DailyEventBacktestEngine(initial_cash=Decimal("100000"), fee_model=fee_model)
    direct = engine.run(**inputs)
    assert direct.trades[0].quantity == 5000
    fee_model.apply.assert_called_once()
    fee_model.reset_mock()
    frozen = engine.run(**inputs, research_opening_orders=ResearchOpeningOrderPolicy())
    assert frozen.trades == direct.trades
    assert [call.kwargs["reference_price"] for call in fee_model.apply.call_args_list] == [11, 10]


def test_buy_search_returns_matching_whole_lot_quote_for_odd_lots_and_tight_cash():
    model = AShareCostFeeModel()
    engine = DailyEventBacktestEngine(initial_cash=Decimal("10000"), fee_model=model)
    context = dict(
        symbol="600001.SH", reference_price=Decimal("12.34"),
        trade_date=date(2026, 7, 1), security_type="stock",
    )
    for lots in range(11):
        expected = model.apply(**context, quantity=lots * 100, side="buy") if lots else None
        cash = lots * 100 * expected.fill_price + expected.total_fee if expected else Decimal()
        assert engine._affordable_buy(desired_quantity=1050, cash=cash, **context) == (
            lots * 100, expected,
        )
    assert engine._affordable_buy(desired_quantity=50, cash=Decimal(10000), **context) == (
        0, None,
    )


def test_backtest_executes_signal_on_next_available_open() -> None:
    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 2), "AAA", "11", "12"),
        _bar(date(2026, 7, 3), "AAA", "13", "13"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[
            TargetWeightSignal(
                signal_date=date(2026, 7, 1),
                symbol="AAA",
                target_weight=Decimal("0.5"),
            )
        ],
        execution_calendar=_calendar("AAA"),
    )

    assert len(result.trades) == 1
    assert result.trades[0].signal_date == date(2026, 7, 1)
    assert result.trades[0].trade_date == date(2026, 7, 2)
    assert result.trades[0].quantity == 4500
    assert result.equity_curve[0].total_equity == Decimal("100000")
    assert result.final_equity == Decimal("109000")
    assert result.total_return == Decimal("0.09")


def test_backtest_rejects_missing_held_bar_without_pending_order() -> None:
    days = _calendar("AAA")["AAA"]
    with pytest.raises(ValueError, match="missing trusted held-position bar.*2026-07-03.*AAA"):
        DailyEventBacktestEngine(initial_cash=Decimal("10000")).run(
            bars=[_bar(day, "AAA", "10", "10") for day in days[:2]],
            signals=[TargetWeightSignal(days[0], "AAA", Decimal("1"))],
            execution_calendar=_calendar("AAA"),
        )


def test_backtest_allows_missing_bar_when_symbol_exchange_is_closed() -> None:
    days = _calendar("AAA")["AAA"]
    result = DailyEventBacktestEngine(initial_cash=Decimal("10000")).run(
        bars=[_bar(day, "AAA", "10", "10") for day in days[:2]],
        signals=[TargetWeightSignal(days[0], "AAA", Decimal("1"))],
        execution_calendar={"AAA": days[:2], "BBB": days},
    )
    assert result.equity_curve[-1].trade_date == days[2]


def test_backtest_rejects_missing_bar_on_scheduled_trade_date() -> None:
    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 2), "BBB", "20", "20"),
        _bar(date(2026, 7, 3), "AAA", "10", "10"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("10000"),
        commission_rate=Decimal("0.001"),
        slippage_bps=Decimal("10"),
        lot_size=100,
    )

    with pytest.raises(ValueError, match="missing trusted execution bar"):
        engine.run(
            bars=bars,
            signals=[
                TargetWeightSignal(
                    signal_date=date(2026, 7, 1),
                    symbol="AAA",
                    target_weight=Decimal("1"),
                )
            ],
            execution_calendar={
                "AAA": [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 3)]
            },
        )


def test_backtest_applies_costs_on_next_scheduled_open() -> None:
    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 2), "AAA", "10", "10"),
        _bar(date(2026, 7, 3), "AAA", "10", "10"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("10000"),
        commission_rate=Decimal("0.001"),
        slippage_bps=Decimal("10"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1"))],
        execution_calendar=_calendar("AAA"),
    )

    assert result.trades[0].trade_date == date(2026, 7, 2)
    assert result.trades[0].fill_price == Decimal("10.010")
    assert result.trades[0].quantity == 900
    assert result.trades[0].commission == Decimal("9.009000")
    assert result.final_equity < Decimal("10000")


def test_backtest_sells_before_buying_on_rebalance() -> None:
    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 1), "BBB", "10", "10"),
        _bar(date(2026, 7, 2), "AAA", "10", "10"),
        _bar(date(2026, 7, 2), "BBB", "10", "10"),
        _bar(date(2026, 7, 3), "AAA", "10", "10"),
        _bar(date(2026, 7, 3), "BBB", "10", "10"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("10000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[
            TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1")),
            TargetWeightSignal(date(2026, 7, 2), "AAA", Decimal("0")),
            TargetWeightSignal(date(2026, 7, 2), "BBB", Decimal("1")),
        ],
        execution_calendar=_calendar("AAA", "BBB"),
    )

    day_three_trades = [
        trade for trade in result.trades if trade.trade_date == date(2026, 7, 3)
    ]
    assert [trade.side for trade in day_three_trades] == ["sell", "buy"]
    assert day_three_trades[1].quantity == 1000


def test_backtest_rejects_invalid_daily_weights() -> None:
    engine = DailyEventBacktestEngine(initial_cash=Decimal("10000"))

    with pytest.raises(ValueError, match="exceed"):
        engine.run(
            bars=[],
            signals=[
                TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("0.6")),
                TargetWeightSignal(date(2026, 7, 1), "BBB", Decimal("0.5")),
            ],
            execution_calendar=_calendar("AAA", "BBB"),
        )


def test_backtest_ordering_is_independent_of_signal_and_bar_order() -> None:
    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 1), "BBB", "10", "10"),
        _bar(date(2026, 7, 2), "AAA", "10", "11"),
        _bar(date(2026, 7, 2), "BBB", "10", "9"),
        _bar(date(2026, 7, 3), "AAA", "11", "11"),
        _bar(date(2026, 7, 3), "BBB", "9", "9"),
    ]
    signals = [
        TargetWeightSignal(date(2026, 7, 1), "BBB", Decimal("0.5")),
        TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("0.5")),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("10000"),
        commission_rate=Decimal("0.001"),
        slippage_bps=Decimal("2"),
        lot_size=100,
    )

    first = engine.run(
        bars=bars,
        signals=signals,
        execution_calendar=_calendar("AAA", "BBB"),
    )
    second = engine.run(
        bars=list(reversed(bars)),
        signals=list(reversed(signals)),
        execution_calendar=_calendar("AAA", "BBB"),
    )

    assert first == second
    assert [trade.symbol for trade in first.trades] == ["AAA", "BBB"]


def test_backtest_rejects_duplicate_bars_and_signals() -> None:
    bar = _bar(date(2026, 7, 1), "AAA", "10", "10")
    signal = TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("0.5"))
    engine = DailyEventBacktestEngine(initial_cash=Decimal("10000"))

    with pytest.raises(ValueError, match="duplicate market bar"):
        engine.run(
            bars=[bar, bar],
            signals=[signal],
            execution_calendar=_calendar("AAA"),
        )
    with pytest.raises(ValueError, match="duplicate target signal"):
        engine.run(
            bars=[bar],
            signals=[signal, signal],
            execution_calendar=_calendar("AAA"),
        )


def test_backtest_requires_a_calendar_for_every_signal_symbol() -> None:
    engine = DailyEventBacktestEngine(initial_cash=Decimal("10000"))

    with pytest.raises(ValueError, match="required for every signal symbol"):
        engine.run(
            bars=[_bar(date(2026, 7, 1), "AAA", "10", "10")],
            signals=[TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1"))],
            execution_calendar={},
        )


def test_backtest_a_share_cost_model_charges_stamp_duty_on_sell() -> None:
    from app.backtest import AShareCostFeeModel

    bars = [
        _bar(date(2026, 7, 1), "AAA", "10", "10"),
        _bar(date(2026, 7, 2), "AAA", "10", "10"),
        _bar(date(2026, 7, 3), "AAA", "10", "10"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        lot_size=100,
        fee_model=AShareCostFeeModel(
            commission_rate=Decimal("0"),
            min_commission=Decimal("0"),
            stamp_duty_rate=Decimal("0.0005"),
            transfer_fee_rate=Decimal("0"),
            exchange_fee_rate=Decimal("0"),
            slippage_bps=Decimal("0"),
        ),
    )

    result = engine.run(
        bars=bars,
        signals=[
            TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1")),
            TargetWeightSignal(date(2026, 7, 2), "AAA", Decimal("0")),
        ],
        execution_calendar=_calendar("AAA"),
    )

    buy_trade = [t for t in result.trades if t.side == "buy"][0]
    sell_trade = [t for t in result.trades if t.side == "sell"][0]
    assert buy_trade.commission == 0
    assert sell_trade.commission == sell_trade.quantity * sell_trade.fill_price * Decimal("0.0005")


def _tradable_bar(
    trade_date: date,
    symbol: str,
    open_: str,
    close: str,
    limit_up: str | None = None,
    limit_down: str | None = None,
    is_suspended: bool = False,
) -> SimpleNamespace:
    bar = _bar(trade_date, symbol, open_, close)
    bar.limit_up = Decimal(limit_up) if limit_up is not None else None
    bar.limit_down = Decimal(limit_down) if limit_down is not None else None
    bar.is_suspended = is_suspended
    return bar


def test_backtest_blocks_buy_at_limit_up() -> None:
    bars = [
        _tradable_bar(date(2026, 7, 1), "AAA", "10", "10"),
        _tradable_bar(date(2026, 7, 2), "AAA", "11", "11", limit_up="11"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1"))],
        execution_calendar=_calendar("AAA"),
    )

    assert all(trade.side == "sell" for trade in result.trades) or not result.trades
    buy_trades = [trade for trade in result.trades if trade.side == "buy"]
    assert buy_trades == []


def test_backtest_blocks_sell_at_limit_down() -> None:
    bars = [
        _tradable_bar(date(2026, 7, 1), "AAA", "10", "10"),
        _tradable_bar(date(2026, 7, 2), "AAA", "11", "11"),
        _tradable_bar(date(2026, 7, 3), "AAA", "9", "9", limit_down="9"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[
            TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1")),
            TargetWeightSignal(date(2026, 7, 2), "AAA", Decimal("0")),
        ],
        execution_calendar=_calendar("AAA"),
    )

    sell_trades = [trade for trade in result.trades if trade.side == "sell"]
    assert sell_trades == []


def test_backtest_blocks_all_trades_when_suspended() -> None:
    bars = [
        _tradable_bar(date(2026, 7, 1), "AAA", "10", "10"),
        _tradable_bar(
            date(2026, 7, 2), "AAA", "10", "10", is_suspended=True
        ),
        _tradable_bar(date(2026, 7, 3), "AAA", "10", "10"),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        lot_size=100,
    )

    result = engine.run(
        bars=bars,
        signals=[
            TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("1")),
            TargetWeightSignal(date(2026, 7, 2), "AAA", Decimal("0")),
        ],
        execution_calendar=_calendar("AAA"),
    )

    assert not any(trade.trade_date == date(2026, 7, 2) for trade in result.trades)


@pytest.mark.parametrize("blocked_bar", [
    {"limit_down": "9"}, {"is_suspended": True},
], ids=["limit_down", "explicit_suspended_input"])
def test_exit_target_retries_when_bar_is_explicitly_untradable(blocked_bar) -> None:
    # Production trusted data omits real suspension days.  The explicit
    # suspended bar exercises the policy boundary only; a missing held bar is
    # covered separately and remains fail-closed.
    days = [date(2026, 7, day) for day in (1, 2, 3, 6)]
    bars = [
        _tradable_bar(days[0], "AAA", "10", "10"),
        _tradable_bar(days[1], "AAA", "10", "10"),
        _tradable_bar(days[2], "AAA", "9", "9", **blocked_bar),
        _tradable_bar(days[3], "AAA", "8", "8"),
    ]
    result = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"), commission_rate=Decimal(),
        slippage_bps=Decimal(),
    ).run(
        bars=bars,
        signals=[
            TargetWeightSignal(days[0], "AAA", Decimal("1")),
            TargetWeightSignal(days[1], "AAA", Decimal()),
        ],
        execution_calendar={"AAA": days},
    )

    assert ENGINE_VERSION == "daily_event_v4"
    assert [(trade.side, trade.signal_date, trade.trade_date) for trade in result.trades] == [
        ("buy", days[0], days[1]), ("sell", days[1], days[3]),
    ]
    blocked = result.execution_events
    assert len(blocked) == 1
    assert blocked[0].status == "retry_scheduled"
    assert blocked[0].trade_date == days[2]
    assert blocked[0].next_execution_date == days[3]
    assert blocked[0].reason
    assert result.positions[-1].trade_date == days[2]


@pytest.mark.parametrize("retry_price, expected_sell", [
    ("8", True), ("2", False),
])
def test_blocked_partial_sell_retries_without_reversing_to_buy(
    retry_price, expected_sell
) -> None:
    days = [date(2026, 7, day) for day in (1, 2, 3, 6)]
    result = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"), commission_rate=Decimal(),
        slippage_bps=Decimal(),
    ).run(
        bars=[
            _tradable_bar(days[0], "AAA", "10", "10"),
            _tradable_bar(days[1], "AAA", "10", "10"),
            _tradable_bar(days[2], "AAA", "9", "9", limit_down="9"),
            _tradable_bar(days[3], "AAA", retry_price, retry_price),
        ],
        signals=[
            TargetWeightSignal(days[0], "AAA", Decimal("0.5")),
            TargetWeightSignal(days[1], "AAA", Decimal("0.4")),
        ],
        execution_calendar={"AAA": days},
    )
    assert result.execution_events[0].status == "retry_scheduled"
    later_trades = [trade for trade in result.trades if trade.trade_date == days[3]]
    if expected_sell:
        assert len(later_trades) == 1
        assert later_trades[0].side == "sell"
        assert later_trades[0].signal_date == days[1]
    else:
        assert later_trades == []
        assert result.execution_events[-1].status == "no_longer_needed"


def test_newer_target_supersedes_blocked_exit() -> None:
    days = [date(2026, 7, day) for day in (1, 2, 3, 6, 7)]
    bars = [
        _tradable_bar(days[0], "AAA", "10", "10"),
        _tradable_bar(days[1], "AAA", "10", "10"),
        _tradable_bar(days[2], "AAA", "9", "9", limit_down="9"),
        _tradable_bar(days[3], "AAA", "10", "10"),
        _tradable_bar(days[4], "AAA", "10", "10"),
    ]
    result = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"), commission_rate=Decimal(),
        slippage_bps=Decimal(),
    ).run(
        bars=bars,
        signals=[
            TargetWeightSignal(days[0], "AAA", Decimal("1")),
            TargetWeightSignal(days[1], "AAA", Decimal()),
            TargetWeightSignal(days[2], "AAA", Decimal("0.5")),
        ],
        execution_calendar={"AAA": days},
    )

    sells = [trade for trade in result.trades if trade.side == "sell"]
    assert len(sells) == 1
    assert sells[0].signal_date == days[2]
    assert sells[0].trade_date == days[3]
    assert sells[0].quantity == 5000
    assert [event.status for event in result.execution_events] == [
        "retry_scheduled", "superseded",
    ]


def test_blocked_exit_on_last_open_date_is_reported_without_fabricated_fill() -> None:
    days = [date(2026, 7, day) for day in (1, 2, 3)]
    result = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"), commission_rate=Decimal(),
        slippage_bps=Decimal(),
    ).run(
        bars=[
            _tradable_bar(days[0], "AAA", "10", "10"),
            _tradable_bar(days[1], "AAA", "10", "10"),
            _tradable_bar(days[2], "AAA", "9", "9", limit_down="9"),
        ],
        signals=[
            TargetWeightSignal(days[0], "AAA", Decimal("1")),
            TargetWeightSignal(days[1], "AAA", Decimal()),
        ],
        execution_calendar={"AAA": days},
    )
    assert [trade.side for trade in result.trades] == ["buy"]
    assert [(event.status, event.next_execution_date) for event in result.execution_events] == [
        ("blocked_final", None),
    ]
    assert result.positions[-1].quantity == 10000


def _run_with_constraints(
    *,
    symbols_weights: list[tuple[str, str, str]],
    constraints_kwargs: dict,
    profiles: dict[str, tuple[str, str]] | None = None,
):
    """Run a one-shot rebalance (signal 7/1 -> execute 7/2) with constraints.

    ``symbols_weights`` entries are (symbol, open price, requested weight).
    """
    symbols = [symbol for symbol, _, _ in symbols_weights]
    bars = []
    for trade_day in _calendar(*symbols)[symbols[0]]:
        for symbol, open_, _ in symbols_weights:
            bars.append(_bar(trade_day, symbol, open_, open_))
    signals = [
        TargetWeightSignal(date(2026, 7, 1), symbol, Decimal(weight))
        for symbol, _, weight in symbols_weights
    ]
    from app.portfolio import PortfolioConstraints

    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("100000"),
        portfolio_constraints=PortfolioConstraints(**constraints_kwargs),
        security_profiles=profiles or {
            symbol: ("stock", "银行") for symbol, _, _ in symbols_weights
        },
    )
    return engine.run(bars=bars, signals=signals, execution_calendar=_calendar(*symbols))


def test_engine_constraints_cap_symbol_weight() -> None:
    # 50% target with a 20% cap and no other limit buys 20% of equity.
    result = _run_with_constraints(
        symbols_weights=[("AAA", "10", "0.5")],
        constraints_kwargs={
            "max_symbol_weight": Decimal("0.20"),
            "max_industry_weight": Decimal("1"),
            "cash_reserve_rate": Decimal("0"),
        },
    )
    trades = [trade for trade in result.trades if trade.symbol == "AAA"]
    assert sum(trade.quantity for trade in trades) == 2000


def test_engine_constraints_enforce_industry_budget() -> None:
    # Two same-industry names at 30% each with a 40% industry cap get scaled
    # down to 20% each (proportional), regardless of the 100% symbol cap.
    result = _run_with_constraints(
        symbols_weights=[("AAA", "10", "0.3"), ("BBB", "20", "0.3")],
        constraints_kwargs={
            "max_symbol_weight": Decimal("1"),
            "max_industry_weight": Decimal("0.40"),
            "cash_reserve_rate": Decimal("0"),
        },
    )
    quantities = {trade.symbol: trade.quantity for trade in result.trades}
    # 20% of 100k at price 10 -> 2000 shares; at price 20 -> 1000 shares.
    assert quantities == {"AAA": 2000, "BBB": 1000}


def test_engine_constraints_reserve_cash_across_targets() -> None:
    # 100% requested weight with a 10% cash reserve only invests 90%.
    result = _run_with_constraints(
        symbols_weights=[("AAA", "10", "1")],
        constraints_kwargs={
            "max_symbol_weight": Decimal("1"),
            "max_industry_weight": Decimal("1"),
            "cash_reserve_rate": Decimal("0.10"),
        },
    )
    assert sum(trade.quantity for trade in result.trades) == 9000


def test_engine_without_constraints_keeps_legacy_behaviour() -> None:
    # Constraint-free engine path is untouched when constraints are None:
    # a 50% target buys 50% of equity exactly as before.
    engine = DailyEventBacktestEngine(initial_cash=Decimal("100000"))
    assert engine.portfolio_constraints is None
    result = engine.run(
        bars=[_bar(day, "AAA", "10", "10") for day in _calendar("AAA")["AAA"]],
        signals=[TargetWeightSignal(date(2026, 7, 1), "AAA", Decimal("0.5"))],
        execution_calendar=_calendar("AAA"),
    )
    assert sum(trade.quantity for trade in result.trades) == 5000
