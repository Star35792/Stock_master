"""Follow the precommitted 510300 cash-reserve comparison one close at a time."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.engine import BacktestResult, ResearchOpeningOrderPolicy
from app.backtest.fees import FeeModel
from app.services.backtest_snapshot import _build_market_snapshot
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.research.challenge_etf_cash_floor import retained_fraction_for_rise
from scripts.research.challenge_etf_rebalance_cost import (
    MINIMUM_NOTIONAL,
    BuyCostFilteredOpeningEngine,
)
from scripts.research.challenge_etf_trend import (
    END,
    ETF_TICK,
    INITIAL_CASH,
    RESERVE_WEIGHT,
    REVIEW_INTERVAL,
    SYMBOL,
    etf_dividends,
    with_etf_limits,
)
from scripts.research.observe_etf_trend import (
    BASELINE_SHA,
    CHECKPOINTS,
    RISK_LIMIT,
    SLIPPAGE_BPS,
    BarEvidence,
    DistributionEvidence,
    ObservationWindow,
    _action_availability,
    _bar_availability,
    _deadline,
    _digest,
    _implementation_digest,
    _json,
    _read_observation_window,
    _read_receipt,
    _record_receipt,
    _scenario_summary,
)

PROTOCOL = "510300_cash_floor_forward_v1"
RECEIPT_DIR = Path("data/research_observations/510300_cash_floor_20261121")
FIRST_REVIEW, FIRST_OPEN = date(2026, 12, 9), date(2026, 12, 10)
CASH_BUFFER = retained_fraction_for_rise(14)


@dataclass(frozen=True)
class ShadowBook:
    name: str
    weight: Decimal
    engine: type[DailyEventBacktestEngine] = DailyEventBacktestEngine
    cash_floor: bool = False
    initial_review_only: bool = False
    stops_on_risk_limit: bool = True


@dataclass(frozen=True)
class ForwardComparison:
    name: str
    receipt_dir: Path
    books: tuple[ShadowBook, ...]


ETF_CANDIDATES = (
    ShadowBook("fixed_10", Decimal("0.10")),
    ShadowBook("cash_floor_exit", RESERVE_WEIGHT, cash_floor=True),
)
CASH_FLOOR = ForwardComparison(
    PROTOCOL, RECEIPT_DIR, (*ETF_CANDIDATES, ShadowBook("cash", Decimal(0))),
)
TURNOVER = ForwardComparison(
    "510300_turnover_forward_v1", Path("data/research_observations/510300_turnover_20261121"),
    (*ETF_CANDIDATES, ShadowBook("cash", Decimal(0), stops_on_risk_limit=False),
     ShadowBook("filter_buys", Decimal("0.10"), engine=BuyCostFilteredOpeningEngine),
     ShadowBook("hold_10", Decimal("0.10"), initial_review_only=True, stops_on_risk_limit=False)),
)


def _run_books(
    window: ObservationWindow, fee: FeeModel, comparison: ForwardComparison,
) -> dict[str, BacktestResult]:
    dividends = etf_dividends(window.actions, expected_count=None)
    amounts = {event.ex_date: event.cash_per_share for event in dividends}
    bars = with_etf_limits(window.bars, amounts)
    review_days = [day for day, entry in window.entry_by_review.items()
                   if day <= window.through and entry in window.cohort]
    # The next calendar session enables scheduling without adding its prices or ledger events.
    known_calendar = {SYMBOL: window.all_sessions[:len(window.sessions) + 1]}
    results = {}
    for book in comparison.books:
        engine = book.engine(initial_cash=INITIAL_CASH, fee_model=fee)
        days = review_days
        if book.initial_review_only:
            days = [day for day in review_days if day == FIRST_REVIEW]
        results[book.name] = engine.run(
            bars=bars, execution_calendar=known_calendar, research_cash_dividends=dividends,
            signals=[TargetWeightSignal(day, SYMBOL, book.weight) for day in days if book.weight],
            research_opening_orders=ResearchOpeningOrderPolicy(
                require_price_limits=True, price_tick=ETF_TICK,
                cash_floor_peak_fraction=CASH_BUFFER if book.cash_floor else None,
                exit_below_cash_floor=book.cash_floor,
            ),
            research_observed_through=window.sessions[-1],
        )
    return results


def _closing_states(result: BacktestResult) -> dict[date, dict]:
    states = {}
    held = {point.trade_date: point.quantity for point in result.positions}
    risk_exits = {event.trigger_date: event.sell_signal_date for event in result.cash_floor_exits}
    risk_by_order = {}
    failures_by_date = defaultdict(list)
    for event in result.execution_events:
        if event.side == "sell" and event.status in {"retry_scheduled", "blocked_final"}:
            failures_by_date[event.trade_date].append(event)
    counts = defaultdict(int)
    last_failure = {}
    peak = INITIAL_CASH
    for point in result.equity_curve:
        day = point.trade_date
        peak = max(peak, point.total_equity)
        if day in risk_exits:
            risk_by_order[risk_exits[day]] = day
        for failure in failures_by_date[day]:
            counts[failure.signal_date] += 1
            last_failure[failure.signal_date] = failure
        state = {
            **asdict(point), "held_units": held.get(day, 0), "peak_equity": peak,
            "action": "no_order", "pending_order": None,
        }
        for pending in result.closing_opening_orders[day]:
            signal_day = pending.order.signal_date
            side = "buy" if pending.order.quantity_delta > 0 else "sell"
            state.update(
                action=f"new_{side}" if signal_day == day else f"pending_{side}",
                pending_order=asdict(pending),
                cash_floor_trigger_date=risk_by_order.get(signal_day),
                failed_sell_attempts=counts[signal_day],
                last_sell_rejection=asdict(last_failure[signal_day])
                if signal_day in last_failure else None,
            )
        states[day] = state
    return states


def _comparison(results: dict[str, BacktestResult], dates: list[date]) -> dict:
    metrics = _scenario_summary(results, set(dates))
    if not dates:
        return metrics
    end = dates[-1]
    for name, result in results.items():
        pending = result.closing_opening_orders[end]
        fills = [trade for trade in result.trades if trade.trade_date <= end]
        sales = {trade.signal_date for trade in fills if trade.side == "sell"}
        points = [point for point in result.equity_curve if dates[0] <= point.trade_date <= end]
        weights = [point.market_value / point.total_equity for point in points
                   if point.total_equity > 0]
        peak = INITIAL_CASH
        first_breach = None
        for point in points:
            peak = max(peak, point.total_equity)
            if peak - point.total_equity >= peak * RISK_LIMIT:
                first_breach = {
                    "trade_date": point.trade_date, "equity": point.total_equity,
                    "peak_equity": peak,
                }
                break
        metrics[name].update(
            maximum_etf_weight=max(weights, default=Decimal(0)),
            fees_and_modeled_slippage=sum(
                (trade.commission + abs(trade.fill_price - trade.reference_price) * trade.quantity
                 for trade in fills),
                Decimal(0),
            ),
            pending_sell_orders=sum(item.order.quantity_delta < 0 for item in pending),
            unresolved_cash_floor_exits=sum(
                item.trigger_date <= end and item.sell_signal_date not in sales
                for item in result.cash_floor_exits
            ),
            first_risk_limit_breach=first_breach,
            risk_limit_breached=first_breach is not None,
        )
        if name == "hold_10":
            fill = next((item for item in fills if item.trade_date == FIRST_OPEN), None)
            rejection = next((item for item in result.execution_events
                              if item.trade_date == FIRST_OPEN and item.side == "buy"), None)
            metrics[name]["initial_entry"] = {
                "status": "filled" if fill else "blocked" if rejection else "no_order",
                "trade": asdict(fill) if fill else None,
                "rejection": asdict(rejection) if rejection else None,
            }
    return metrics


def _turnover_differences(metrics: dict) -> dict:
    if "filter_buys" not in metrics:
        return {}
    candidate = metrics["filter_buys"]
    differences = {}
    for name in ("fixed_10", "hold_10"):
        reference = metrics[name]
        entry = reference.get("initial_entry")
        differences[name] = {
            "return_difference": candidate["return"] - reference["return"],
            "drawdown_reduction": candidate["maximum_drawdown"] - reference["maximum_drawdown"],
            "simulated_trades_saved": reference["simulated_trades"] - candidate["simulated_trades"],
            "fees_and_slippage_saved": reference["fees_and_modeled_slippage"]
            - candidate["fees_and_modeled_slippage"],
            "reference_initial_entry": entry["status"] if entry else None,
            "reference_risk_limit_breached": reference["risk_limit_breached"],
        }
    return differences


def _turnover_roster(comparison: ForwardComparison) -> dict:
    return {
        book.name: {
            "target_weight": book.weight,
            "review_interval": REVIEW_INTERVAL
            if book.weight and not book.initial_review_only else None,
            "one_entry_only": book.initial_review_only,
            "cash_buffer_peak_fraction": CASH_BUFFER if book.cash_floor else None,
            "minimum_add_notional": MINIMUM_NOTIONAL
            if book.engine is BuyCostFilteredOpeningEngine else None,
            "stops_comparison_on_risk_limit": book.stops_on_risk_limit,
        }
        for book in comparison.books
    }


def _daily_plan(
    window: ObservationWindow, review: date, opening: date, states: dict,
    market_evidence: dict[date, BarEvidence], distributions: dict[date, DistributionEvidence],
    *, protocol: str, implementation: str, predecessor: str | None, roster_sha: str | None,
) -> tuple[dict, datetime]:
    inputs = _build_market_snapshot(
        start_date=END + timedelta(days=1), end_date=review, symbols=[SYMBOL],
        bars=[bar for bar in window.bars if END < bar.trade_date <= review],
        corporate_actions=[event for event in window.actions if END < event.ex_date <= review],
        execution_calendar={SYMBOL: [day for day in window.sessions if END < day <= review]},
    )
    bars = {day.isoformat(): asdict(item) for day, item in market_evidence.items() if day <= review}
    events = {day.isoformat(): asdict(item) for day, item in distributions.items() if day <= review}
    available_at = max([
        session_settle_at(review),
        *(item.published_at for day, item in market_evidence.items() if day <= review),
        *(item.published_at for day, item in distributions.items() if day <= review),
    ])
    plan = {
        "protocol": protocol, "implementation_sha256": implementation,
        "baseline_sha256": BASELINE_SHA, "forward_input_sha256": inputs["sha256"],
        "publication_evidence_sha256": _digest(_json([bars, events])),
        "prior_receipt_sha256": predecessor, "review_date": review, "opening_date": opening,
        "portfolios": {name: series[review] for name, series in states.items()},
    }
    if roster_sha is not None:
        plan["roster_sha256"] = roster_sha
    return plan, available_at


def observe_cash_floor(
    connection: duckdb.DuckDBPyConnection, *, now: datetime, receipt_dir: Path | None = None,
    record: bool = False, comparison: ForwardComparison = CASH_FLOOR,
) -> dict:
    receipt_dir = comparison.receipt_dir if receipt_dir is None else receipt_dir
    has_turnover_controls = comparison.name == TURNOVER.name
    window = _read_observation_window(connection, now)
    calendar_through = window.all_sessions[-1]
    if calendar_through >= FIRST_REVIEW and FIRST_REVIEW not in window.all_sessions:
        raise ValueError("the registered first review is absent from the trusted calendar")
    if calendar_through >= FIRST_OPEN and (
        next(iter(window.entry_by_review.items()), None) != (FIRST_REVIEW, FIRST_OPEN)
    ):
        raise ValueError("the trusted calendar no longer matches the registered starting pair")
    report = {
        "protocol": comparison.name, "as_of": window.now, "symbol": SYMBOL,
        "initial_cash_per_portfolio": INITIAL_CASH,
        "target_weights": {book.name: book.weight for book in comparison.books},
        "cash_buffer_peak_fraction": CASH_BUFFER, "baseline_sha256": BASELINE_SHA,
        "rebalance_interval": REVIEW_INTERVAL, "slippage_bps": SLIPPAGE_BPS,
        "risk_limit": RISK_LIMIT,
        "checkpoints": CHECKPOINTS, "calendar_through": calendar_through,
        "scheduled_first_review": FIRST_REVIEW, "scheduled_first_open": FIRST_OPEN,
        "known_comparison_sessions": len(window.cohort),
        "completed_shadow_sessions": 0, "precommitted_shadow_sessions": 0, "sealed_closes": 0,
    }
    roster_sha = None
    if has_turnover_controls:
        roster = _turnover_roster(comparison)
        roster_sha = _digest(_json(roster))
        report.update(
            roster=roster, roster_sha256=roster_sha, turnover_differences={},
        )
    if gap := window.market_gap:
        if record:
            raise ValueError("cannot seal a close across incomplete market input")
        return {**report, "status": "market_data_gap", **gap,
                "completed_shadow_sessions": None, "precommitted_shadow_sessions": None,
                "sealed_closes": None}
    if any(bar.security_type != "etf" for bar in window.bars):
        raise ValueError("trusted market inputs do not describe an ETF")
    market_evidence = _bar_availability(connection, window.sessions[-1], window.now)
    if set(market_evidence) != {day for day in window.sessions if day > END}:
        raise ValueError("published ETF evidence does not cover each forward close")
    distributions = _action_availability(connection, window.sessions[-1], window.now)
    fee = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=SLIPPAGE_BPS,
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    order_engines = {book.engine for book in comparison.books}
    implementation = _implementation_digest(
        fee, observe_cash_floor, retained_fraction_for_rise, *order_engines,
    )
    report.update(
        implementation_sha256=implementation, trusted_closes_through=window.sessions[-1],
        forward_bars=len(market_evidence),
    )
    if FIRST_REVIEW > window.through:
        if record:
            raise ValueError("the first scheduled comparison close has not settled")
        return {**report, "status": "waiting_for_first_review"}
    if not window.cohort:
        if record:
            raise ValueError("the official next opening is unavailable for the first close")
        return {**report, "status": "waiting_for_next_calendar_session"}

    observed = [day for day in window.cohort if day <= window.through]
    first_index = window.all_sessions.index(window.cohort[0])
    predecessors = window.all_sessions[first_index - 1:first_index - 1 + len(window.cohort)]
    required = [(day, opening) for day, opening in zip(predecessors, window.cohort, strict=True)
                if day <= window.through]
    last_close = window.sessions[-1]
    can_seal_latest = bool(required) and last_close == required[-1][0]
    if record and not can_seal_latest:
        raise ValueError("the last settled close has no next opening in this comparison")

    results = _run_books(window, fee, comparison)
    states = {name: _closing_states(result) for name, result in results.items()}
    replay_metrics = _comparison(results, observed)
    failure_date = min((
        replay_metrics[book.name]["first_risk_limit_breach"]["trade_date"]
        for book in comparison.books if book.stops_on_risk_limit
        and replay_metrics.get(book.name, {}).get("first_risk_limit_breach") is not None
    ), default=None)
    prior_digest = None
    missing_open = None
    to_seal = None
    receipts = []
    for review, opening in required:
        if failure_date is not None and review >= failure_date:
            if record:
                raise ValueError("a comparison portfolio reached the 30% drawdown limit")
            break
        plan, available_at = _daily_plan(
            window, review, opening, states, market_evidence, distributions,
            protocol=comparison.name, implementation=implementation, predecessor=prior_digest,
            roster_sha=roster_sha,
        )
        path = receipt_dir / f"{review.isoformat()}.json"
        digest = _read_receipt(path, plan, available_at, opening, window.now)
        if record and review == last_close:
            digest = _record_receipt(path, plan, available_at, opening)
        if digest is None:
            if record:
                raise ValueError("an earlier daily close has no timely comparison receipt")
            missing_open = opening
            if window.now < _deadline(opening):
                to_seal = plan
            break
        receipts.append({"review_date": review, "opening_date": opening, "sha256": digest})
        prior_digest = digest

    precommitted = [
        day for day in observed
        if (missing_open is None or day < missing_open)
        and (failure_date is None or day <= failure_date)
    ]
    primary = _comparison(results, precommitted)
    if failure_date in precommitted:
        status = "risk_limit_breached"
    elif len(precommitted) < len(observed):
        status = "retrospective_replay_missing_receipt"
    elif len(precommitted) == CHECKPOINTS[-1]:
        status = "comparison_complete"
    elif not observed:
        status = "awaiting_open"
    elif not can_seal_latest:
        status = "waiting_for_next_calendar_session"
    else:
        status = "shadow_observation"
    checkpoints = {}
    for count in CHECKPOINTS:
        scenarios = _comparison(results, precommitted[:count])
        checkpoints[count] = {
            "complete": len(precommitted) >= count,
            "precommitted_shadow_sessions": min(count, len(precommitted)),
            "scenarios": scenarios,
        }
        if has_turnover_controls:
            checkpoints[count]["turnover_differences"] = _turnover_differences(scenarios)
    if has_turnover_controls:
        report["turnover_differences"] = _turnover_differences(primary)
    return {
        **report, "status": status, "completed_shadow_sessions": len(observed),
        "precommitted_shadow_sessions": len(precommitted), "sealed_closes": len(receipts),
        "first_missing_receipt_open": missing_open, "next_plan_to_seal": to_seal,
        "receipts": receipts, "scenarios": primary,
        "retrospective_replay_scenarios": replay_metrics
        if len(precommitted) < len(observed) else {},
        "checkpoint_results": checkpoints,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-decision", action="store_true")
    protocols = {"cash-floor": CASH_FLOOR, "turnover": TURNOVER}
    parser.add_argument("--comparison", choices=protocols, default="cash-floor")
    args = parser.parse_args()
    try:
        with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
            connection.begin()
            report = observe_cash_floor(
                connection, now=datetime.now(SHANGHAI), record=args.record_decision,
                comparison=protocols[args.comparison],
            )
    except (ValueError, OSError, duckdb.Error) as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}))
        raise SystemExit(2) from None
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
