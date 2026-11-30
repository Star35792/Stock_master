"""Probe the fixed 100,000-yuan volume-stability candidate on trusted daily bars.

By default each segment starts with cash. An explicit event scenario can
replay the same scheduled decisions with continuous holdings and cash.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import duckdb
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from app.backtest import (
    BacktestResult,
    DailyEventBacktestEngine,
    TargetWeightSignal,
    build_fee_model,
)
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import ResearchOpeningOrderPolicy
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
MAIN_BOARDS = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
SLIPPAGES = (Decimal("2"), Decimal("15"))
EXTRA_ACTION_FIELDS = ("bonus_share_ratio", "transfer_share_ratio", "rights_issue_ratio",
                       "rights_issue_price", "split_ratio")

_SCORE_SQL = """
WITH sessions AS (
    SELECT trade_date FROM market.trading_calendar
    WHERE exchange = 'SH' AND is_open AND trade_date <= $as_of_date
    ORDER BY trade_date DESC LIMIT 20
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
    HAVING count(*) = 20 AND count(DISTINCT b.trade_date) = 20
       AND sum(b.amount) >= 1000000000
)
SELECT symbol, cv FROM scores WHERE day_status = 'normal' ORDER BY cv, symbol
"""


def score_snapshot(
    connection: duckdb.DuckDBPyConnection, as_of_date: date
) -> list[tuple[str, Decimal]]:
    rows = connection.execute(_SCORE_SQL, {"as_of_date": as_of_date}).fetchall()
    return [(symbol, score) for symbol, score in rows if stock_board(symbol) in MAIN_BOARDS]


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


def continuous_scenario(
    connection: duckdb.DuckDBPyConnection, boundaries: list[date],
    assumptions: ContinuousScenarioAssumptions,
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
        candidates = score_snapshot(connection, day)
        if len(candidates) < PICKS:
            return {**report, "status": "insufficient_candidates", "signal_date": day}
        selected = {symbol for symbol, _ in candidates[:PICKS]}
        for symbol in selected:
            first_selected.setdefault(symbol, day)
        signals.extend(
            TargetWeightSignal(day, symbol, TARGET_WEIGHT if symbol in selected else Decimal(0))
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
    scenarios = []
    final_selected = {
        signal.symbol for signal in signals
        if signal.signal_date == boundaries[-2] and signal.target_weight > 0
    }
    for (execution, input_bars, policy), tax_rate, bps in product(
        execution_cases, (Decimal(0), Decimal("0.20")), SLIPPAGES,
    ):
        fee_model = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=bps)
        engine = DailyEventBacktestEngine(initial_cash=INITIAL_CASH, fee_model=fee_model)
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
        scenarios.append({
            **case,
            **summarize(result),
            "status": "simulated_fills" if result.trades else "no_fills",
            "final_equity": result.final_equity,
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
            "maximum_stock_weight": max(
                point.market_value / point.total_equity for point in result.equity_curve
            ),
        })
    statuses = {case["status"] for case in scenarios}
    if "simulated_fills" in statuses:
        status = "continuous_diagnostic_only"
    else:
        status = "no_fills" if "no_fills" in statuses else "blocked_execution_input"
    return {**report, "status": status, "scenarios": scenarios}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--continuous-scenario", type=Path)
    args = parser.parse_args()
    if args.start_date >= args.end_date:
        parser.error("start-date must be earlier than end-date")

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
            report.update(continuous_scenario(connection, boundaries, assumptions))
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
