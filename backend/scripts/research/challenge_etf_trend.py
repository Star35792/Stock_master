"""Replay a fixed 510300 ETF trend rule from the trusted market layer."""

from __future__ import annotations

import argparse
import json
from collections import deque
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import EquitySnapshot, ResearchOpeningOrderPolicy
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.backtest.tradability import AShareTradabilityPolicy, TradabilityCheck
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from scripts.ingest.collect_510300_early_market import (
    END as EARLY_END,
    START as EARLY_START,
    exchange_days,
)

SYMBOL = "510300.SH"
START, END = date(2016, 7, 25), date(2026, 11, 20)
INITIAL_CASH = Decimal(100_000)
WINDOW = 200
REVIEW_INTERVAL = 20
STOCK_WEIGHT = Decimal("0.50")
BUFFERED_WEIGHT = Decimal("0.40")
LOWER_WEIGHT = Decimal("0.30")
RESERVE_WEIGHT = Decimal("0.25")
ETF_TICK = Decimal("0.001")
EXPECTED_DIVIDENDS = 10
STRESS_WINDOWS = {
    "2018": (date(2018, 1, 1), date(2018, 12, 31)),
    "2020_h1": (date(2020, 1, 1), date(2020, 6, 30)),
    "2021_2023": (date(2021, 1, 1), date(2023, 12, 31)),
    "2024_2026": (date(2024, 1, 1), END),
}
EARLY_STRESS_WINDOWS = {
    "2015_first_selloff": (date(2015, 6, 15), date(2015, 7, 8)),
    "2015_wide_selloff": (date(2015, 6, 15), date(2015, 8, 26)),
    "2015_rebound": (date(2015, 8, 27), date(2015, 12, 31)),
    "2016_circuit_breaker_week": (date(2016, 1, 4), date(2016, 1, 7)),
}
EARLY_PHASE = 13  # Align the early review grid with the 2016-07-25 cohort.


def trend_signals(
    bars: list[SimpleNamespace], dividends: dict[date, Decimal], *, weight: Decimal = STOCK_WEIGHT,
    phase: int = 0,
) -> list[TargetWeightSignal]:
    """Use solely the total-return index available at each observation close."""
    if not 0 <= phase < REVIEW_INTERVAL:
        raise ValueError("ETF review phase must fall within one review interval")
    dates = [bar.trade_date for bar in bars]
    if dates != sorted(set(dates)):
        raise ValueError("ETF signal dates must be strictly increasing")
    values: deque[Decimal] = deque(maxlen=WINDOW)
    result = []
    previous_close = None
    index = Decimal(100)
    first_review = WINDOW - 1 + phase
    for offset, bar in enumerate(bars):
        close = bar.close
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            raise ValueError(f"invalid ETF close on {bar.trade_date}")
        if previous_close is not None:
            index *= (close + dividends.get(bar.trade_date, Decimal(0))) / previous_close
        previous_close = close
        values.append(index)
        if offset >= first_review and (offset - first_review) % REVIEW_INTERVAL == 0:
            target = weight if index * WINDOW > sum(values) else Decimal(0)
            result.append(TargetWeightSignal(bar.trade_date, SYMBOL, target))
    return result


def etf_dividends(
    actions: list[SimpleNamespace], *, expected_count: int | None = EXPECTED_DIVIDENDS,
) -> list[ResearchCashDividend]:
    if expected_count is not None and len(actions) != expected_count:
        raise ValueError(f"expected {expected_count} published ETF distributions")
    result = []
    seen = set()
    for action in actions:
        if (
            action.action_type != "cash_dividend" or action.ex_date in seen
            or action.record_date is None or action.payment_date is None
            or action.cash_dividend is None or action.cash_dividend <= 0
            or any(getattr(action, field) not in (None, 0) for field in (
                "bonus_share_ratio", "transfer_share_ratio", "rights_issue_ratio", "split_ratio",
            ))
        ):
            raise ValueError(f"incomplete or ambiguous ETF distribution on {action.ex_date}")
        seen.add(action.ex_date)
        result.append(ResearchCashDividend(
            SYMBOL, action.record_date, action.ex_date, action.payment_date, action.cash_dividend,
        ))
    return result


def with_etf_limits(
    bars: list[SimpleNamespace], dividends: dict[date, Decimal],
) -> list[SimpleNamespace]:
    """Derive a 10% scenario band from the previous close and known ex-date cash."""
    previous_close = None
    prepared = []
    for bar in bars:
        fields = vars(bar).copy()
        if previous_close is not None:
            reference = previous_close - dividends.get(bar.trade_date, Decimal(0))
            if reference <= 0:
                raise ValueError(f"nonpositive ETF limit reference on {bar.trade_date}")
            down = (reference * Decimal("0.90")).quantize(ETF_TICK, rounding=ROUND_HALF_UP)
            up = (reference * Decimal("1.10")).quantize(ETF_TICK, rounding=ROUND_HALF_UP)
            if (bar.limit_down is not None and bar.limit_down != down) or (
                bar.limit_up is not None and bar.limit_up != up
            ):
                raise ValueError(f"stored ETF limits conflict with scenario on {bar.trade_date}")
            if not down <= bar.low <= min(bar.open, bar.close) <= max(
                bar.open, bar.close
            ) <= bar.high <= up:
                raise ValueError(f"ETF prices conflict with scenario limits on {bar.trade_date}")
            fields.update(limit_up=up, limit_down=down)
        previous_close = bar.close
        prepared.append(SimpleNamespace(**fields))
    return prepared


class SellDelayStress(AShareTradabilityPolicy):
    """Block sells during the first scheduled opens after every review."""

    def __init__(self, sessions: list[date], signals: list[TargetWeightSignal], opens: int):
        super().__init__()
        signal_dates = {signal.signal_date for signal in signals}
        self.blocked_dates = {
            blocked_date
            for index, session in enumerate(sessions)
            if session in signal_dates
            for blocked_date in sessions[index + 1:index + 1 + opens]
        }

    def check(self, bar: SimpleNamespace) -> TradabilityCheck:
        check = super().check(bar)
        if bar.trade_date in self.blocked_dates and check.can_sell:
            return TradabilityCheck(check.can_buy, False, "scheduled open unavailable in stress")
        return check


def shock_drawdown(curve: list[EquitySnapshot], sessions: int | None) -> dict:
    """Append a fixed ETF shock and withhold sales. None writes the ETF value to zero."""
    loss_fraction = Decimal(1) if sessions is None else Decimal(1) - Decimal("0.90") ** sessions
    peak = INITIAL_CASH
    worst = {"maximum_drawdown": Decimal(0), "anchor_date": None}
    for point in curve:
        peak = max(peak, point.total_equity)
        stressed_equity = point.total_equity - point.market_value * loss_fraction
        drawdown = stressed_equity / peak - Decimal(1)
        if drawdown < worst["maximum_drawdown"]:
            worst = {"maximum_drawdown": drawdown, "anchor_date": point.trade_date}
    return worst


def replay(
    connection: duckdb.DuckDBPyConnection, *, phase: int | None = None, early: bool = False,
    continuous: bool = False,
) -> dict:
    if early and continuous:
        raise ValueError("select one ETF history window")
    includes_early_history = early or continuous
    start_date = EARLY_START if includes_early_history else START
    end_date = EARLY_END if early else END
    review_phase = (EARLY_PHASE if includes_early_history else 0) if phase is None else phase
    stress_windows = (EARLY_STRESS_WINDOWS if early else
                      {**EARLY_STRESS_WINDOWS, **STRESS_WINDOWS} if continuous else STRESS_WINDOWS)
    expected_distributions = 4 if early else EXPECTED_DIVIDENDS + (4 if continuous else 0)
    repository = WarmResearchReadRepository(connection)
    inputs = dict(symbols=[SYMBOL], start_date=start_date, end_date=end_date)
    bars = repository.list_daily_bars(**inputs, adjust_type="none", enrich_price_limits=False)
    calendar = repository.load_execution_calendar(**inputs)
    if [bar.trade_date for bar in bars] != calendar[SYMBOL]:
        raise ValueError(f"trusted ETF bars cover {len(bars)} of {len(calendar[SYMBOL])} sessions")
    if includes_early_history:
        early_dates = exchange_days()
        if calendar[SYMBOL][:len(early_dates)] != early_dates:
            raise ValueError("early history differs from the independently verified SSE calendar")
    if len(bars) <= WINDOW or any(bar.security_type != "etf" for bar in bars):
        raise ValueError("trusted ETF identity or warm-up coverage is incomplete")
    actions = repository.list_corporate_actions(**inputs)
    dividends = etf_dividends(actions, expected_count=expected_distributions)
    amounts = {event.ex_date: event.cash_per_share for event in dividends}
    prepared = with_etf_limits(bars, amounts)
    trend = trend_signals(prepared, amounts, phase=review_phase)
    if not trend:
        raise ValueError("trusted ETF coverage does not reach the first review")
    session_offsets = {session: index for index, session in enumerate(calendar[SYMBOL])}
    controls = {
        "trend_50": trend,
        "trend_40": trend_signals(prepared, amounts, weight=BUFFERED_WEIGHT, phase=review_phase),
        "trend_30": trend_signals(prepared, amounts, weight=LOWER_WEIGHT, phase=review_phase),
        "trend_25": trend_signals(prepared, amounts, weight=RESERVE_WEIGHT, phase=review_phase),
        "rebalance_50": [TargetWeightSignal(s.signal_date, SYMBOL, STOCK_WEIGHT) for s in trend],
        "rebalance_40": [TargetWeightSignal(s.signal_date, SYMBOL, BUFFERED_WEIGHT) for s in trend],
        "rebalance_30": [TargetWeightSignal(s.signal_date, SYMBOL, LOWER_WEIGHT) for s in trend],
        "rebalance_25": [TargetWeightSignal(s.signal_date, SYMBOL, RESERVE_WEIGHT) for s in trend],
        "buy_once_100": [TargetWeightSignal(trend[0].signal_date, SYMBOL, Decimal(1))],
        "cash": [],
    }
    results = []
    analyzer = BacktestPerformanceAnalyzer()
    policy = ResearchOpeningOrderPolicy(require_price_limits=True, price_tick=ETF_TICK)
    for name, signals in controls.items():
        cases = [(2, 0), (15, 0)]
        if name != "buy_once_100" and signals:
            cases.extend([(15, 1), (15, 3)])
        for bps, blocked_sell_opens in cases:
            # A single all-in research commission includes venue charges.
            fee = build_fee_model(
                fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
                sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0),
                exchange_fee_rate=Decimal(0),
            )
            tradability = SellDelayStress(calendar[SYMBOL], signals, blocked_sell_opens)
            result = DailyEventBacktestEngine(
                initial_cash=INITIAL_CASH, fee_model=fee, tradability_policy=tradability,
            ).run(
                bars=prepared, signals=signals, execution_calendar=calendar,
                research_cash_dividends=dividends, research_opening_orders=policy,
            )
            investment_curve = [
                point for point in result.equity_curve if point.trade_date >= trend[0].signal_date
            ]
            performance = analyzer.analyze_equity(
                initial_cash=INITIAL_CASH,
                equities=[point.total_equity for point in investment_curve],
            )
            stress = {}
            running_peak = INITIAL_CASH
            running_drawdowns = []
            for point in investment_curve:
                running_peak = max(running_peak, point.total_equity)
                running_drawdowns.append((
                    point.trade_date, point.total_equity / running_peak - Decimal(1),
                ))
            for label, (start, end) in stress_windows.items():
                equity = [p.total_equity for p in investment_curve if start <= p.trade_date <= end]
                if not equity:
                    continue
                opening_cash = next(
                    (p.total_equity for p in reversed(investment_curve) if p.trade_date < start),
                    INITIAL_CASH,
                )
                period = analyzer.analyze_equity(initial_cash=opening_cash, equities=equity)
                stress[label] = {
                    "return": period.total_return, "maximum_drawdown": period.maximum_drawdown,
                    "worst_from_running_peak": min(
                        drawdown for day, drawdown in running_drawdowns if start <= day <= end
                    ),
                }
            results.append({
                "case": name, "slippage_bps": bps, "blocked_sell_opens": blocked_sell_opens,
                "return": result.total_return,
                "annualized_return": performance.annualized_return,
                "maximum_drawdown": performance.maximum_drawdown, "trades": len(result.trades),
                "blocked_sell_events": sum(
                    event.reason == "scheduled open unavailable in stress"
                    for event in result.execution_events
                ),
                "maximum_execution_lag_sessions": max((
                    session_offsets[trade.trade_date] - session_offsets[trade.signal_date]
                    for trade in result.trades
                ), default=0),
                "maximum_etf_weight": max(p.market_value / p.total_equity
                                          for p in result.equity_curve),
                "final_equity": result.final_equity,
                "retrospective_periods": stress,
                "counterfactual_drawdown": {
                    sessions: shock_drawdown(investment_curve, sessions)
                    for sessions in (1, 3, 4, 6, 10)
                },
                "total_etf_loss_drawdown": shock_drawdown(investment_curve, None),
            })
    return {
        "status": "exploratory",
        "sessions": len(bars),
        "review_phase": review_phase,
        "window": "early" if early else "continuous" if continuous else "baseline",
        "signal_count": len(trend),
        "invested_signal_count": sum(signal.target_weight > 0 for signal in trend),
        "first_decision": trend[0].signal_date,
        "market_snapshot": _build_market_snapshot(
            **inputs, bars=bars, corporate_actions=actions, execution_calendar=calendar,
        ),
        "scenarios": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", type=int, choices=(0, 5, 10, 13, 15))
    windows = parser.add_mutually_exclusive_group()
    windows.add_argument("--early", action="store_true")
    windows.add_argument("--continuous", action="store_true")
    args = parser.parse_args()
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        try:
            result = replay(connection, phase=args.phase, early=args.early,
                            continuous=args.continuous)
        except ValueError as error:
            result = {"status": "insufficient_market_evidence", "reason": str(error)}
    print(json.dumps({**result, "symbol": SYMBOL, "scenario_only": True}, default=str, indent=2))


if __name__ == "__main__":
    main()
