"""Probe the fixed 100,000-yuan volume-stability candidate on trusted daily bars.

By default each segment starts with cash. An explicit event scenario can
replay the same scheduled decisions with continuous holdings and cash.
"""

from __future__ import annotations

import argparse
import json
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from decimal import ROUND_DOWN, Decimal
from hashlib import sha256
from itertools import product
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Annotated, Any, Literal

import duckdb
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.backtest import (
    BacktestResult,
    DailyEventBacktestEngine,
    TargetWeightSignal,
    build_fee_model,
)
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import CashStressBudget, FrozenOpeningOrder, ResearchOpeningOrderPolicy
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.config.settings import source_code_version
from app.market.stock_board import StockBoard, stock_board
from app.repositories.research_read import WarmResearchReadRepository
from app.repositories.warm_layer import WarmLayerStore
from app.schemas.dividend_scenario import exact_decimal
from app.services.backtest_snapshot import _build_market_snapshot

INITIAL_CASH = Decimal("100000")
TARGET_WEIGHT = Decimal("0.05")
PICKS = 10
REBALANCE_SESSIONS = 20
VOLUME_LOOKBACK_SESSIONS = 20
DRAWDOWN_CLOSES = 21
VOLUME_RANK_WEIGHT = 3
DRAWDOWN_RANK_WEIGHT = 1
VOLATILITY_CLOSES = 21
VOLATILITY_MIX_LIMIT = Decimal("0.5")
MAXIMUM_SECURITY_TARGET = Decimal("0.075")
MAIN_BOARDS = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
SLIPPAGES = (Decimal("2"), Decimal("15"))
OPENING_BUY_CAP_MULTIPLIER = Decimal("1.02")
EXTRA_ACTION_FIELDS = ("bonus_share_ratio", "transfer_share_ratio", "rights_issue_ratio",
                       "rights_issue_price", "split_ratio")

_SCORE_SQL = """
WITH sessions AS (
    SELECT trade_date FROM market.trading_calendar
    WHERE exchange = 'SH' AND is_open AND trade_date <= $as_of_date
    ORDER BY trade_date DESC LIMIT $lookback_sessions
), scores AS (
    SELECT b.symbol,
           CAST(stddev_pop(b.volume) / avg(b.volume) AS DECIMAL(24,10)) AS cv,
           max(b.special_treatment_status)
               FILTER (WHERE b.trade_date = $as_of_date) AS day_status
    FROM market.daily_bar AS b JOIN sessions USING (trade_date)
    WHERE b.trade_date BETWEEN (SELECT min(trade_date) FROM sessions) AND $as_of_date
      AND b.security_type = 'stock' AND b.adjust_type = 'none'
      AND b.quality_status = 'trusted' AND NOT coalesce(b.is_suspect, false)
      AND b.is_suspended = false AND b.volume > 0 AND b.amount > 0 AND b.close > 0
    GROUP BY b.symbol
    HAVING count(*) = $lookback_sessions AND count(DISTINCT b.trade_date) = $lookback_sessions
       AND count_if(b.trade_date = $as_of_date) = 1
       AND sum(b.amount) >= 50000000 * $lookback_sessions
)
SELECT symbol, cv FROM scores
WHERE NOT $require_normal_status OR day_status = 'normal'
ORDER BY cv, symbol
"""


def score_snapshot(
    connection: duckdb.DuckDBPyConnection, as_of_date: date, *, require_normal_status: bool = True,
) -> list[tuple[str, Decimal]]:
    rows = connection.execute(
        _SCORE_SQL,
        {"as_of_date": as_of_date, "lookback_sessions": VOLUME_LOOKBACK_SESSIONS,
         "require_normal_status": require_normal_status},
    ).fetchall()
    return [(symbol, score) for symbol, score in rows if stock_board(symbol) in MAIN_BOARDS]


def maximum_price_drawdown(closes: list[Decimal]) -> Decimal:
    peak = closes[0]
    drawdown = Decimal(0)
    for close in closes[1:]:
        peak = max(peak, close)
        drawdown = max(drawdown, 1 - close / peak)
    return drawdown.quantize(Decimal("0.0000000001"))


def _signal_closes(
    connection: duckdb.DuckDBPyConnection, day: date, symbols: list[str], lookback: int,
) -> tuple[list[date], dict[str, list[Decimal]]]:
    sessions = [row[0] for row in connection.execute(
        "SELECT trade_date FROM market.trading_calendar "
        "WHERE exchange = 'SH' AND is_open AND trade_date <= ? "
        "ORDER BY trade_date DESC LIMIT ?", [day, lookback],
    ).fetchall()][::-1]
    if len(set(sessions)) != lookback or sessions[-1] != day:
        raise ValueError(f"missing unique signal lookback sessions: {day}")

    closes = {symbol: {} for symbol in symbols}
    for symbol, trade_date, close in connection.execute(
        "SELECT symbol, trade_date, close FROM market.prices_qfq "
        "WHERE security_type = 'stock' AND trade_date BETWEEN ? AND ? "
        "AND trade_date IN (SELECT unnest(?)) AND symbol IN (SELECT unnest(?::VARCHAR[]))",
        [sessions[0], day, sessions, symbols],
    ).fetchall():
        if trade_date in closes[symbol]:
            raise ValueError(f"duplicate QFQ signal input: {symbol} {trade_date}")
        closes[symbol][trade_date] = close

    histories = {
        symbol: [daily[session] for session in sessions]
        for symbol, daily in closes.items()
        if len(daily) == lookback and all(
            isinstance(close, Decimal) and close.is_finite() and close > 0
            for close in daily.values()
        )
    }
    return sessions, histories


def drawdown_comparison_picks(connection: duckdb.DuckDBPyConnection, day: date) -> dict:
    volume_scores = dict(score_snapshot(connection, day))
    sessions, histories = _signal_closes(connection, day, list(volume_scores), DRAWDOWN_CLOSES)
    inputs = []
    drawdown_scores = {}
    for symbol, history in sorted(histories.items()):
        inputs.append((symbol, volume_scores[symbol], history))
        drawdown_scores[symbol] = maximum_price_drawdown(history)

    volume_ranks = sorted(volume_scores[symbol] for symbol in drawdown_scores)
    drawdown_ranks = sorted(drawdown_scores.values())

    def doubled_average_rank(values: list[Decimal], value: Decimal) -> int:
        return bisect_left(values, value) + bisect_right(values, value) - 1

    def composite_key(symbol: str) -> tuple[int, str]:
        volume = doubled_average_rank(volume_ranks, volume_scores[symbol])
        drawdown = doubled_average_rank(drawdown_ranks, drawdown_scores[symbol])
        return VOLUME_RANK_WEIGHT * volume + DRAWDOWN_RANK_WEIGHT * drawdown, symbol

    signal_input = json.dumps([sessions, inputs], default=str).encode()
    baseline = sorted(drawdown_scores, key=lambda symbol: (volume_scores[symbol], symbol))
    return {
        "signal_date": day,
        "volume_pool_size": len(volume_scores),
        "common_pool_size": len(inputs),
        "signal_input_sha256": sha256(signal_input).hexdigest(),
        "baseline": baseline[:PICKS],
        "low_drawdown": sorted(drawdown_scores, key=composite_key)[:PICKS],
    }


def inverse_volatility_weights(
    histories: dict[str, list[Decimal]],
) -> tuple[dict[str, Decimal], str]:
    if len(histories) != PICKS or any(
        len(prices) != VOLATILITY_CLOSES for prices in histories.values()
    ):
        raise ValueError("inverse-volatility weights require ten complete 21-close histories")
    volatilities = {}
    for symbol, closes in histories.items():
        returns = [close / prior - 1 for prior, close in zip(closes[:-1], closes[1:], strict=True)]
        mean = sum(returns) / len(returns)
        volatilities[symbol] = (sum((r - mean) ** 2 for r in returns) / len(returns)).sqrt()

    volatility_floor = median(volatilities.values()) / 2
    if not volatility_floor:
        return dict.fromkeys(histories, TARGET_WEIGHT), "zero_median_equal"

    inverse = {symbol: 1 / max(sigma, volatility_floor) for symbol, sigma in volatilities.items()}
    stock_budget = PICKS * TARGET_WEIGHT
    total_inverse = sum(inverse.values())
    raw = {symbol: stock_budget * relative / total_inverse for symbol, relative in inverse.items()}
    maximum_deviation = max(raw.values()) - TARGET_WEIGHT
    tilt = VOLATILITY_MIX_LIMIT
    if maximum_deviation > 0:
        tilt = min(tilt, (MAXIMUM_SECURITY_TARGET - TARGET_WEIGHT) / maximum_deviation)
    weights = {
        symbol: (TARGET_WEIGHT + tilt * (weight - TARGET_WEIGHT)).quantize(
            Decimal("0.000000000001"), rounding=ROUND_DOWN,
        )
        for symbol, weight in raw.items()
    }
    # Round down to preserve the cap, then put the small residual on the smallest target.
    smallest = min(weights, key=lambda symbol: (weights[symbol], symbol))
    weights[smallest] += stock_budget - sum(weights.values())
    return weights, "capped_shrink" if tilt < VOLATILITY_MIX_LIMIT else "standard_shrink"


class DividendScenarioAssumption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(pattern=r"^\d{6}\.(SH|SZ)$")
    market_source: str = Field(min_length=1, max_length=50)
    disclosure_date: date
    record_date: date
    ex_date: date
    payment_date: date
    cash_per_share: Annotated[
        Decimal, BeforeValidator(exact_decimal), Field(gt=0, max_digits=14, decimal_places=6)
    ]
    notice: str = Field(min_length=1, max_length=100)
    raw_snapshot_id: int = Field(gt=0, strict=True)
    notice_pdf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SuspensionScenarioAssumption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(pattern=r"^\d{6}\.(SH|SZ)$")
    first_suspended_date: date
    resume_date: date
    suspension_raw_snapshot_id: int = Field(gt=0, strict=True)
    resumption_raw_snapshot_id: int = Field(gt=0, strict=True)
    suspension_pdf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    resumption_pdf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ContinuousScenarioAssumptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dividends: list[DividendScenarioAssumption]
    suspensions: list[SuspensionScenarioAssumption]


def suspended_marks(
    bars: list[SimpleNamespace],
    calendar: dict[str, list[date]],
    actions: list[SimpleNamespace],
    assumptions: list[SuspensionScenarioAssumption],
) -> list[SimpleNamespace]:
    """Carry the last trusted close across explicitly documented missing sessions."""
    by_key = {(bar.symbol, bar.trade_date): bar for bar in bars}
    marks = {}
    for assumption in assumptions:
        symbol = assumption.symbol
        days = calendar.get(symbol, [])
        start, resume = assumption.first_suspended_date, assumption.resume_date
        if start not in days or resume not in days or not days[0] < start < resume:
            raise ValueError(f"suspension must be bracketed by calendar sessions: {symbol}")
        prior = by_key.get((symbol, days[days.index(start) - 1]))
        resumed = by_key.get((symbol, resume))
        for observed in (prior, resumed):
            if (
                observed is None or observed.adjust_type != "none" or observed.is_suspended
                or not isinstance(observed.close, Decimal)
                or not observed.close.is_finite() or observed.close <= 0
            ):
                raise ValueError(f"missing trusted suspension boundary quote: {symbol}")
        if any(action.symbol == symbol and start <= action.ex_date < resume for action in actions):
            raise ValueError(f"corporate action during frozen suspension valuation: {symbol}")
        for day in days[days.index(start):days.index(resume)]:
            key = (symbol, day)
            if key in by_key or key in marks:
                raise ValueError(f"suspension conflicts with observed or duplicate input: {key}")
            marks[key] = SimpleNamespace(
                symbol=symbol, trade_date=day, adjust_type="none",
                open=prior.close, close=prior.close, is_suspended=True,
            )
    return list(marks.values())


def match_dividend_scenario(
    actions: list[SimpleNamespace], assumptions: list[DividendScenarioAssumption]
) -> list[ResearchCashDividend]:
    pending = {}
    for assumption in assumptions:
        key = (assumption.symbol, assumption.ex_date)
        if key in pending:
            raise ValueError(f"duplicate dividend scenario assumption: {key}")
        if not (
            assumption.disclosure_date < assumption.record_date
            < assumption.ex_date <= assumption.payment_date
        ):
            raise ValueError(f"invalid disclosure, registration or payment dates: {key}")
        pending[key] = assumption

    matched = []
    for action in actions:
        key = (action.symbol, action.ex_date)
        assumption = pending.pop(key, None)
        if assumption is None:
            raise ValueError(f"unmatched or duplicate market action: {key}")
        if (
            action.action_type != "cash_dividend"
            or action.source_name != assumption.market_source
            or action.cash_dividend != assumption.cash_per_share
            or action.record_date not in (None, assumption.record_date)
            or action.payment_date not in (None, assumption.payment_date)
            or any(getattr(action, field) not in (None, 0) for field in EXTRA_ACTION_FIELDS)
        ):
            raise ValueError(f"dividend scenario conflicts with market action: {key}")
        matched.append(ResearchCashDividend(
            assumption.symbol, assumption.record_date, assumption.ex_date,
            assumption.payment_date, assumption.cash_per_share,
        ))
    if pending:
        raise ValueError(f"dividend scenario has no matching market action: {sorted(pending)}")
    return matched


def action_exposure(
    actions: list[SimpleNamespace], first_selected: dict[str, date]
) -> tuple[list[SimpleNamespace], list[dict]]:
    """Identify events that could affect an account starting without holdings."""
    exposed = []
    prior = []
    for action in actions:
        first_signal = first_selected[action.symbol]
        if action.record_date is not None and action.record_date >= action.ex_date:
            raise ValueError(f"market registration date conflicts with ex date: {action.symbol}")
        if action.ex_date <= first_signal:
            prior.append({
                "symbol": action.symbol,
                "source": action.source_name,
                "action_type": action.action_type,
                "ex_date": action.ex_date,
                "first_positive_signal": first_signal,
            })
        else:
            exposed.append(action)
    return exposed, prior


def summarize(result: BacktestResult) -> dict:
    performance = BacktestPerformanceAnalyzer().analyze_equity(
        initial_cash=INITIAL_CASH,
        equities=[point.total_equity for point in result.equity_curve],
    )
    return {
        "return": result.total_return,
        "maximum_drawdown": performance.maximum_drawdown,
        "annualized_volatility": performance.annualized_volatility,
        "sharpe_ratio": performance.sharpe_ratio,
        "trade_count": len(result.trades),
        "fees": sum(trade.commission for trade in result.trades),
    }


def probe_segment(
    connection: duckdb.DuckDBPyConnection, start_date: date, end_date: date
) -> dict:
    candidates = score_snapshot(connection, start_date)
    report = {
        "signal_date": start_date,
        "end_date": end_date,
        "eligible_st_snapshot_count": len(candidates),
    }
    if len(candidates) < PICKS:
        return {**report, "status": "insufficient_candidates"}

    repository = WarmResearchReadRepository(connection)
    symbols = [symbol for symbol, _ in candidates[:PICKS]]
    market_range = dict(symbols=symbols, start_date=start_date, end_date=end_date)
    actions = repository.list_corporate_actions(**market_range)
    if actions:
        return {
            **report,
            "status": "blocked_corporate_actions",
            "action_count": len(actions),
            "first_action": {
                "symbol": actions[0].symbol,
                "ex_date": actions[0].ex_date,
                "record_date": actions[0].record_date,
                "payment_date": actions[0].payment_date,
            },
        }

    bars = repository.list_daily_bars(**market_range, adjust_type="none")
    calendar = repository.load_execution_calendar(**market_range)
    signals = [TargetWeightSignal(start_date, symbol, TARGET_WEIGHT) for symbol in symbols]
    scenarios = []
    for bps in SLIPPAGES:
        fee_model = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=bps)
        engine = DailyEventBacktestEngine(initial_cash=INITIAL_CASH, fee_model=fee_model)
        try:
            result = engine.run(bars=bars, execution_calendar=calendar, signals=signals)
        except ValueError as exc:
            return {**report, "status": "blocked_execution_input", "reason": str(exc)}
        if not result.trades:
            return {**report, "status": "no_fills"}
        scenarios.append({"slippage_bps": bps, **summarize(result)})
    return {**report, "status": "snapshot_diagnostic_only", "scenarios": scenarios}


class ProtectedOpeningBuyEngine(DailyEventBacktestEngine):
    def _freeze_opening_order(
        self, signal: TargetWeightSignal, execution_date: date, close_bar: Any,
        equity: Decimal, held: int, cash: Decimal, *, price_tick: Decimal,
        stress_budget: CashStressBudget | None = None,
    ) -> FrozenOpeningOrder:
        order = super()._freeze_opening_order(
            signal, execution_date, close_bar, equity, held, cash,
            price_tick=price_tick, stress_budget=stress_budget,
        )
        if order.quantity_delta <= 0:
            return order
        assert order.buy_price_ceiling is not None
        protected_limit = (close_bar.close * OPENING_BUY_CAP_MULTIPLIER).quantize(
            price_tick, rounding=ROUND_DOWN,
        )
        return replace(order, buy_price_ceiling=min(order.buy_price_ceiling, protected_limit))


def continuous_scenario(
    connection: duckdb.DuckDBPyConnection, boundaries: list[date],
    assumptions: ContinuousScenarioAssumptions,
    *, selections: dict[date, list[str]] | None = None,
    weights_by_date: dict[date, dict[str, Decimal]] | None = None,
    opening_price_arm: Literal["baseline", "protected"] | None = None,
) -> dict:
    report = {
        "segments_restart_in_cash": False,
        "scenario_only": True,
        "execution_eligible": False,
        "event_provenance": "operator_reviewed_references",
        "event_assumptions": assumptions.model_dump(mode="json"),
    }
    if len(boundaries) < 2:
        return {**report, "status": "insufficient_sessions"}

    signals = []
    previous = set()
    first_selected = {}
    for day in boundaries[:-1]:
        if selections is None:
            selected = {symbol for symbol, _ in score_snapshot(connection, day)[:PICKS]}
        else:
            selected = set(selections[day])
        if len(selected) != PICKS:
            return {**report, "status": "insufficient_candidates", "signal_date": day}
        if weights_by_date is None:
            weights = dict.fromkeys(selected, TARGET_WEIGHT)
        else:
            weights = weights_by_date.get(day, {})
            if (
                weights.keys() != selected
                or any(
                    not w.is_finite() or not 0 < w <= MAXIMUM_SECURITY_TARGET
                    for w in weights.values()
                )
                or sum(weights.values()) != PICKS * TARGET_WEIGHT
            ):
                return {**report, "status": "invalid_target_weights", "signal_date": day}
        for symbol in selected:
            first_selected.setdefault(symbol, day)
        signals.extend(
            TargetWeightSignal(day, symbol, weights.get(symbol, Decimal(0)))
            for symbol in sorted(selected | previous)
        )
        previous = selected

    repository = WarmResearchReadRepository(connection)
    symbols = sorted({signal.symbol for signal in signals})
    market_range = dict(symbols=symbols, start_date=boundaries[0], end_date=boundaries[-1])
    actions = repository.list_corporate_actions(**market_range)
    try:
        exposed_actions, prior_actions = action_exposure(actions, first_selected)
        report["actions_before_first_possible_position"] = prior_actions
        if selections is not None:
            # One file covers both arms. Each arm still checks every potentially exposed action.
            prior_keys = {(action["symbol"], action["ex_date"]) for action in prior_actions}
            assumptions = ContinuousScenarioAssumptions(
                dividends=[
                    item for item in assumptions.dividends
                    if item.symbol in first_selected
                    and (item.symbol, item.ex_date) not in prior_keys
                ],
                suspensions=[
                    item for item in assumptions.suspensions if item.symbol in first_selected
                ],
            )
            report["event_assumptions"] = assumptions.model_dump(mode="json")
        dividends = match_dividend_scenario(exposed_actions, assumptions.dividends)
    except ValueError as exc:
        return {**report, "status": "blocked_corporate_actions", "reason": str(exc)}

    bars = repository.list_daily_bars(**market_range, adjust_type="none")
    calendar = repository.load_execution_calendar(**market_range)
    report["market_snapshot"] = _build_market_snapshot(
        **market_range, bars=bars, corporate_actions=actions, execution_calendar=calendar
    )
    report["signal_sha256"] = sha256(
        json.dumps([asdict(signal) for signal in signals], sort_keys=True, default=str).encode()
    ).hexdigest()
    report["signal_dates"] = boundaries[:-1]
    incomplete_limits = {
        (bar.symbol, bar.trade_date)
        for bar in bars if bar.limit_up is None or bar.limit_down is None
    }
    try:
        marks = suspended_marks(bars, calendar, actions, assumptions.suspensions)
    except ValueError as exc:
        return {**report, "status": "blocked_suspension_input", "reason": str(exc)}
    report["suspended_mark_count"] = len(marks)
    report["suspended_mark_policy"] = "carry_last_trusted_close_no_fills"
    report["suspended_mark_sha256"] = sha256(
        json.dumps([vars(mark) for mark in marks], sort_keys=True, default=str).encode()
    ).hexdigest()
    stored_bars = repository.list_daily_bars(
        **market_range, adjust_type="none", enrich_price_limits=False,
    )
    report["stored_market_sha256"] = _build_market_snapshot(
        **market_range, bars=stored_bars, corporate_actions=actions, execution_calendar=calendar,
    )["sha256"]
    incomplete_stored_limits = {
        (bar.symbol, bar.trade_date)
        for bar in stored_bars if bar.limit_up is None or bar.limit_down is None
    }
    execution_cases = (
        ("sized_at_open", bars, None),
        ("frozen_at_signal_close", bars, ResearchOpeningOrderPolicy()),
        ("frozen_and_require_input_limits", bars, ResearchOpeningOrderPolicy(True)),
        ("frozen_and_require_stored_limits", stored_bars, ResearchOpeningOrderPolicy(True)),
    )
    if opening_price_arm is not None:
        execution_cases = execution_cases[1:]
    engine_class = (
        ProtectedOpeningBuyEngine if opening_price_arm == "protected" else DailyEventBacktestEngine
    )
    scenarios = []
    final_selected = {
        signal.symbol for signal in signals
        if signal.signal_date == boundaries[-2] and signal.target_weight > 0
    }
    for (execution, input_bars, policy), tax_rate, bps in product(
        execution_cases, (Decimal(0), Decimal("0.20")), SLIPPAGES,
    ):
        fee_model = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=bps)
        engine = engine_class(initial_cash=INITIAL_CASH, fee_model=fee_model)
        case = {
            "execution_case": execution,
            "slippage_bps": bps,
            "dividend_tax_reserve_rate": tax_rate,
        }
        try:
            result = engine.run(
                bars=input_bars + marks, execution_calendar=calendar, signals=signals,
                research_cash_dividends=dividends, assumed_dividend_tax_rate=tax_rate,
                research_opening_orders=policy,
            )
        except ValueError as exc:
            scenarios.append({**case, "status": "blocked_execution_input", "reason": str(exc)})
            continue
        final = result.equity_curve[-1]
        event_counts = Counter(
            f"{event.side}: {event.reason}" for event in result.execution_events
        )
        blocked_orders = {
            (event.signal_date, event.symbol, event.side, event.reason)
            for event in result.execution_events
            if event.status in {"retry_scheduled", "blocked_final"}
        }
        orders = [asdict(order) for order in result.frozen_opening_orders if order.quantity_delta]
        stock_weights = [point.market_value / point.total_equity for point in result.equity_curve]
        equity_dates = [point.trade_date.isoformat() for point in result.equity_curve]
        equity_by_date = {point.trade_date: point.total_equity for point in result.equity_curve}
        scenarios.append({
            **case,
            **summarize(result),
            "status": "simulated_fills" if result.trades else "no_fills",
            "final_equity": result.final_equity,
            "equity_session_count": len(equity_dates),
            "equity_dates_sha256": sha256("\n".join(equity_dates).encode()).hexdigest(),
            "final_stock_value": final.market_value,
            "final_nontarget_stock_value": sum(
                p.market_value for p in result.positions
                if p.trade_date == final.trade_date and p.symbol not in final_selected
            ),
            "dividend_receivable": final.dividend_receivable,
            "dividend_accruals": [asdict(item) for item in result.research_dividends],
            "frozen_order_count": len(orders),
            "frozen_orders_sha256": sha256(
                json.dumps(orders, sort_keys=True, default=str).encode()
            ).hexdigest() if policy is not None else None,
            "execution_event_counts": dict(event_counts),
            "blocked_order_counts": dict(Counter(
                f"{side}: {reason}" for _, _, side, reason in sorted(blocked_orders)
            )),
            "fills_without_both_price_limits": sum(
                (trade.symbol, trade.trade_date) in incomplete_limits for trade in result.trades
            ),
            "fills_without_both_stored_price_limits": sum(
                (trade.symbol, trade.trade_date) in incomplete_stored_limits
                for trade in result.trades
            ),
            "average_stock_weight": sum(stock_weights) / len(stock_weights),
            "maximum_stock_weight": max(stock_weights),
            "maximum_security_weight": max((
                point.market_value / equity_by_date[point.trade_date] for point in result.positions
            ), default=Decimal(0)),
        })
    statuses = {case["status"] for case in scenarios}
    if "simulated_fills" in statuses:
        status = "continuous_diagnostic_only"
    else:
        status = "no_fills" if "no_fills" in statuses else "blocked_execution_input"
    return {**report, "status": status, "scenarios": scenarios}


def compare_low_drawdown(
    connection: duckdb.DuckDBPyConnection, boundaries: list[date],
    assumptions: ContinuousScenarioAssumptions,
) -> dict:
    report = {
        "execution_eligible": False,
        "signal_price_layer": "market.prices_qfq",
        "signal_price_release_binding_verified": False,
        "signal_definition": {
            "volume_lookback_sessions": VOLUME_LOOKBACK_SESSIONS,
            "drawdown_lookback_closes": DRAWDOWN_CLOSES,
            "volume_rank_weight": VOLUME_RANK_WEIGHT,
            "drawdown_rank_weight": DRAWDOWN_RANK_WEIGHT,
            "picks": PICKS,
            "rebalance_sessions": REBALANCE_SESSIONS,
        },
        "event_assumptions": assumptions.model_dump(mode="json"),
        "signal_evidence": [],
    }
    if len(boundaries) < 2:
        return {**report, "status": "insufficient_sessions"}
    for day in boundaries[:-1]:
        try:
            picks = drawdown_comparison_picks(connection, day)
        except (ValueError, duckdb.CatalogException) as exc:
            return {
                **report, "status": "blocked_signal_input", "signal_date": day, "reason": str(exc),
            }
        report["signal_evidence"].append(picks)
        if picks["common_pool_size"] < PICKS:
            return {**report, "status": "insufficient_common_candidates", "signal_date": day}

    arms = {}
    for arm in ("baseline", "low_drawdown"):
        selections = {picks["signal_date"]: picks[arm] for picks in report["signal_evidence"]}
        arms[arm] = continuous_scenario(connection, boundaries, assumptions, selections=selections)

    return {**report, **_paired_comparison(arms, "low_drawdown")}


def compare_inverse_volatility(
    connection: duckdb.DuckDBPyConnection, boundaries: list[date],
    assumptions: ContinuousScenarioAssumptions,
) -> dict:
    evidence: list[dict] = []
    report = {
        "execution_eligible": False,
        "signal_price_layer": "market.prices_qfq",
        "signal_price_release_binding_verified": False,
        "signal_definition": {
            "volume_lookback_sessions": VOLUME_LOOKBACK_SESSIONS,
            "volatility_lookback_closes": VOLATILITY_CLOSES,
            "volatility_estimator": "population_standard_deviation_of_simple_daily_returns",
            "volatility_floor_fraction_of_median": Decimal("0.5"),
            "inverse_volatility_mix_limit": VOLATILITY_MIX_LIMIT,
            "maximum_security_target": MAXIMUM_SECURITY_TARGET,
            "picks": PICKS,
            "rebalance_sessions": REBALANCE_SESSIONS,
        },
        "event_assumptions": assumptions.model_dump(mode="json"),
        "signal_evidence": evidence,
    }
    if len(boundaries) < 2:
        return {**report, "status": "insufficient_sessions"}

    selections = {}
    risk_weights = {}
    for day in boundaries[:-1]:
        scores = score_snapshot(connection, day)[:PICKS]
        symbols = [symbol for symbol, _ in scores]
        if len(symbols) != PICKS:
            return {**report, "status": "insufficient_candidates", "signal_date": day}
        try:
            sessions, histories = _signal_closes(connection, day, symbols, VOLATILITY_CLOSES)
        except (ValueError, duckdb.CatalogException) as exc:
            return {
                **report, "status": "blocked_signal_input", "signal_date": day, "reason": str(exc),
            }
        if len(histories) != PICKS:
            return {
                **report, "status": "blocked_signal_input", "signal_date": day,
                "missing_history_symbols": sorted(set(symbols) - histories.keys()),
            }
        weights, policy = inverse_volatility_weights(histories)
        inputs = [(symbol, score, histories[symbol]) for symbol, score in scores]
        signal_input = json.dumps([sessions, inputs], default=str).encode()
        evidence.append({
            "signal_date": day,
            "symbols": symbols,
            "signal_input_sha256": sha256(signal_input).hexdigest(),
            "inverse_volatility_targets": weights,
            "weight_policy": policy,
        })
        selections[day] = symbols
        risk_weights[day] = weights

    arms = {
        "baseline": continuous_scenario(connection, boundaries, assumptions, selections=selections),
        "inverse_volatility": continuous_scenario(
            connection, boundaries, assumptions,
            selections=selections, weights_by_date=risk_weights,
        ),
    }
    return {**report, **_paired_comparison(arms, "inverse_volatility")}


def _paired_comparison(arms: dict, challenger: str) -> dict:
    case_fields = (
        "execution_case", "slippage_bps", "dividend_tax_reserve_rate", "equity_dates_sha256",
    )
    comparable_sharpe = {}
    for arm, result in arms.items():
        comparable_sharpe[arm] = {
            tuple(case[field] for field in case_fields): case["sharpe_ratio"]
            for case in result.get("scenarios", [])
            if case["status"] == "simulated_fills" and case["sharpe_ratio"] is not None
        }
    baseline, candidate = comparable_sharpe["baseline"], comparable_sharpe[challenger]
    differences = [
        {
            **dict(zip(case_fields, key, strict=True)),
            f"{challenger}_minus_baseline_sharpe": candidate[key] - sharpe,
        }
        for key, sharpe in baseline.items() if key in candidate
    ]
    return {
        "status": "paired_diagnostic_only" if differences else "comparison_incomplete",
        "arms": arms,
        "paired_sharpe_differences": differences,
    }


def compare_opening_price_cap(
    connection: duckdb.DuckDBPyConnection, boundaries: list[date],
    assumptions: ContinuousScenarioAssumptions,
) -> dict:
    baseline = continuous_scenario(
        connection, boundaries, assumptions, opening_price_arm="baseline",
    )
    protected = continuous_scenario(
        connection, boundaries, assumptions, opening_price_arm="protected",
    )
    arms = {"baseline": baseline, "opening_price_cap": protected}
    evidence_fields = (
        "signal_sha256", "market_snapshot", "stored_market_sha256", "suspended_mark_sha256",
    )
    report = {
        "scenario_only": True,
        "execution_eligible": False,
        "opening_buy_cap_multiplier": OPENING_BUY_CAP_MULTIPLIER,
        "uses_baseline_quantity_and_reserve_rule": True,
    }
    if any(baseline.get(field) != protected.get(field) for field in evidence_fields):
        return {**report, "status": "comparison_input_mismatch", "arms": arms}
    return {**report, **_paired_comparison(arms, "opening_price_cap")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--continuous-scenario", type=Path)
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--compare-low-drawdown", action="store_true")
    comparison.add_argument("--compare-inverse-volatility", action="store_true")
    comparison.add_argument("--compare-opening-price-cap", action="store_true")
    args = parser.parse_args()
    if args.start_date >= args.end_date:
        parser.error("start-date must be earlier than end-date")
    if args.compare_low_drawdown and args.continuous_scenario is None:
        parser.error("--compare-low-drawdown requires --continuous-scenario")
    if args.compare_inverse_volatility and args.continuous_scenario is None:
        parser.error("--compare-inverse-volatility requires --continuous-scenario")
    if args.compare_opening_price_cap and args.continuous_scenario is None:
        parser.error("--compare-opening-price-cap requires --continuous-scenario")

    root = WarmLayerStore()
    store = WarmLayerStore(base_release_tag=root.base_release_tag_for(args.release_tag))
    with store.connect(release_tag=args.release_tag, read_only=True) as connection:
        sessions = [
            day for (day,) in connection.execute(
                "SELECT trade_date FROM market.trading_calendar "
                "WHERE exchange = 'SH' AND is_open AND trade_date BETWEEN ? AND ? "
                "ORDER BY trade_date", [args.start_date, args.end_date],
            ).fetchall()
        ]
        boundaries = sessions[:-1:REBALANCE_SESSIONS] + sessions[-1:]
        report = {
            "release_tag": args.release_tag,
            "initial_cash": INITIAL_CASH,
            "target_stock_weight": PICKS * TARGET_WEIGHT,
            "historical_availability_verified": False,
        }
        if args.continuous_scenario:
            content = args.continuous_scenario.read_bytes()
            assumptions = ContinuousScenarioAssumptions.model_validate_json(content)
            run_scenario = continuous_scenario
            if args.compare_low_drawdown:
                run_scenario = compare_low_drawdown
            if args.compare_inverse_volatility:
                run_scenario = compare_inverse_volatility
            if args.compare_opening_price_cap:
                run_scenario = compare_opening_price_cap
            report.update(run_scenario(connection, boundaries, assumptions))
            report["code_version"] = source_code_version()
            report["script_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
            report["scenario_file_sha256"] = sha256(content).hexdigest()
        else:
            report["segments_restart_in_cash"] = True
            report["segments"] = [
                probe_segment(connection, start, end)
                for start, end in zip(boundaries, boundaries[1:], strict=False)
            ]
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
