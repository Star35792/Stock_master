"""Preregister and replay the 510300 deadline-and-redeposit paper comparison."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb

from scripts.ingest.advance_510300_research_market import SHANGHAI, session_settle_at
from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    load_rates,
    maturity,
    redeemable_curve,
)
from scripts.research.challenge_deposit_equity_exit import bank_bases
from scripts.research.challenge_deposit_equity_sleeve import (
    DEPOSIT_PRINCIPAL,
    LOSS_LIMIT,
    TRADING_CASH,
    run_sleeve,
)
from scripts.research.challenge_etf_deadline_budget import (
    REFUSAL_BUDGET,
    TRANSIENT_RESERVE,
    cash_bases,
    outcome,
    run_candidate,
)
from scripts.research.challenge_etf_entry_windows import Market
from scripts.research.challenge_etf_exit_cash_redeposit import (
    add_interest,
    deposit_after_exit,
    transfer_terms,
)
from scripts.research.challenge_etf_exit_liquidity import HeldState
from scripts.research.challenge_etf_intraday_exit import (
    Mark,
    drawdown,
    exit_fees,
    observed_paths,
)
from scripts.research.challenge_etf_trend import END, SYMBOL, etf_dividends, with_etf_limits
from scripts.research.observe_etf_cash_floor import FIRST_OPEN, FIRST_REVIEW
from scripts.research.observe_etf_trend import (
    BASELINE_SHA,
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
    _snapshot,
)

PROTOCOL = "510300_dividend_deadline_redeposit_forward_v1"
RECEIPT_DIR = Path("data/research_observations/510300_deadline_redeposit_20261121")
CHECKPOINTS = (20, 60, 126, 252)
BPS = 15
BANK_MODE = "frozen_historical_offer_scenario"


def preregistration(implementation: str) -> dict:
    return {
        "protocol": PROTOCOL, "symbol": SYMBOL, "implementation_sha256": implementation,
        "historical_baseline_sha256": BASELINE_SHA, "bank_rates_sha256": RATE_SHA256,
        "first_review": FIRST_REVIEW, "first_open": FIRST_OPEN, "checkpoints": CHECKPOINTS,
        "deposit_principal": DEPOSIT_PRINCIPAL, "trading_cash": TRADING_CASH,
        "deposit_term_months": 12, "bank_mode": BANK_MODE,
        "risk_limit": LOSS_LIMIT, "max_refused_opens_in_stress_case": REFUSAL_BUDGET,
        "transient_bank_buffer": TRANSIENT_RESERVE, "slippage_bps": BPS,
        "transfer_delay_open_days": 1,
        "comparisons": ("dividend_deadline_redeposit", "dividend_deadline_zero_cash_yield",
                        "full_year_deposit"),
    }


def first_risk_day(marks: list[Mark]) -> date | None:
    peak = marks[0].equity
    for mark in marks:
        peak = max(peak, mark.equity)
        if mark.equity <= (1 - LOSS_LIMIT) * peak:
            return mark.day
    return None


def book_values(curves: dict[str, list[Mark]], through: date) -> dict:
    selected = {name: [mark for mark in marks if mark.day <= through]
                for name, marks in curves.items()}
    return {name: {"terminal_equity": marks[-1].equity, "intraday_drawdown": drawdown(marks).value}
            for name, marks in selected.items()}


def bank_contract(
    funded: date, original: Decimal, review: date, rates: RateTable,
) -> dict:
    opened = funded
    due = maturity(opened, 12)
    observed_maturities = []
    while due <= review:
        observed_maturities.append(due)
        opened = due
        due = maturity(opened, 12)
    # Use the same path and cent rounding as the benchmark at each civil maturity.
    principal = redeemable_curve(
        [funded - timedelta(days=1), funded, *observed_maturities], rates, 12,
        starting_cash=original, include_early_interest=False,
    )[-1]
    return {"state": "open" if review >= funded else "planned", "original_funding_day": funded,
            "principal": principal, "term_start": opened, "term_maturity": due,
            "annual_rate_pct": rates.as_of(opened).one_year_pct}


def observe(
    connection: duckdb.DuckDBPyConnection, *, now: datetime, receipt_dir: Path = RECEIPT_DIR,
    register: bool = False, record: bool = False,
) -> dict:
    window = _read_observation_window(connection, now)
    now = window.now
    calendar = window.all_sessions
    if calendar[-1] >= FIRST_OPEN and window.entry_by_review.get(FIRST_REVIEW) != FIRST_OPEN:
        raise ValueError("the official calendar differs from the registered first opening")
    if window.cohort and window.cohort[0] != FIRST_OPEN:
        raise ValueError("the official cohort begins on a different opening")
    implementation = _implementation_digest(
        exit_fees(BPS), observe, bank_bases, run_candidate, run_sleeve, redeemable_curve,
        deposit_after_exit, HeldState, observed_paths,
    )
    plan = preregistration(implementation)
    base_available = session_settle_at(END)
    registration_path = receipt_dir / "registration.json"
    report = {**plan, "as_of": now, "calendar_through": calendar[-1],
              "scheduled_known_openings": len(window.cohort), "observed_openings": 0,
              "qualified_openings": 0, "sealed_daily_closes": 0}
    if gap := window.market_gap:
        if register or record:
            raise ValueError("trusted market data has a gap")
        return {**report, "status": "market_data_gap", **gap,
                "observed_openings": None, "qualified_openings": None}
    # Use the review day's auction deadline, so registration cannot see its opening either.
    registration = _read_receipt(registration_path, plan, base_available, FIRST_REVIEW, now)
    if register:
        if calendar[-1] < FIRST_OPEN:
            raise ValueError("the first review and opening must be on the trusted calendar")
        load_rates()
        registration = _record_receipt(registration_path, plan, base_available, FIRST_REVIEW)
    report["registration_sha256"] = registration
    if registration is None:
        if record:
            raise ValueError("missing timely preregistration")
        return {**report, "status": "not_registered"}
    report["trusted_closes_through"] = window.sessions[-1]
    if FIRST_REVIEW > window.through:
        if record:
            raise ValueError("the first review close has not settled")
        return {**report, "status": "waiting_for_first_review"}
    if not window.cohort:
        if record:
            raise ValueError("the first opening is unavailable on the official calendar")
        return {**report, "status": "waiting_for_first_calendar_open"}
    return {**report, **daily_comparison(connection, window, receipt_dir, registration, record)}


def daily_comparison(
    connection: duckdb.DuckDBPyConnection, window: ObservationWindow, receipt_dir: Path,
    registration: str, record: bool,
) -> dict:
    rates = load_rates()
    last = window.sessions[-1]
    bar_proofs = _bar_availability(connection, last, window.now)
    action_proofs = _action_availability(connection, last, window.now)
    if set(bar_proofs) != {day for day in window.sessions if day > END}:
        raise ValueError("trusted publication evidence does not cover the forward price prefix")
    if {event.ex_date for event in window.actions if event.ex_date > END} != set(action_proofs):
        raise ValueError("a forward distribution has no timely publication evidence")
    if any(bar.security_type != "etf" for bar in window.bars):
        raise ValueError("the trusted trade bars are not ETF evidence")
    events = etf_dividends(window.actions, expected_count=None)
    cash_per_share = {event.ex_date: event.cash_per_share for event in events}
    prepared = with_etf_limits(window.bars, cash_per_share)
    first = window.all_sessions.index(FIRST_REVIEW)
    days = window.sessions[first:]
    # One known next session is enough to freeze the latest order without pricing it.
    market = Market(window.all_sessions[:first + len(days) + 1], prepared, events)
    bank, vested = bank_bases(days, rates)
    end = first + len(days) - 1
    result, exit_ = run_candidate(market, first, end, BPS, bank, vested, dividend_aware=True)
    _, lower_cash, cash_marks = observed_paths(result, prepared[first:], bank)
    bank_transfer, interest = deposit_after_exit(result, rates, 1)
    lower_bound = add_interest(lower_cash, interest)
    supplemented = add_interest(cash_marks, interest)
    curves = {
        "dividend_deadline_redeposit": supplemented,
        "dividend_deadline_zero_cash_yield": cash_marks,
        "full_year_deposit": [Mark(day, "redeemable", amount) for day, amount in
                              zip(days, redeemable_curve(days, rates, 12), strict=True)],
    }
    breach = first_risk_day(supplemented)
    definite = first_risk_day(lower_bound)
    baseline = curves["full_year_deposit"][-1].equity
    assessment = outcome(result, prepared[first:], bank, vested, baseline, exit_,
                         dividend_aware=True)
    proof_failures = dict.fromkeys(assessment["unsupported_price_bands"], "unsupported_price_band")
    refusals = [event.trade_date for event in result.execution_events if event.side == "sell"]
    if len(refusals) > REFUSAL_BUDGET:
        proof_failures[refusals[REFUSAL_BUDGET]] = "refusal_budget_exhausted"
    previous_protected = None
    for point, deposit, principal in zip(result.equity_curve, bank, vested, strict=True):
        if point.market_value <= 0:
            continue
        protected, transient = cash_bases(point.cash, point.dividend_receivable, deposit, principal,
                                           dividend_aware=True)
        if transient > TRANSIENT_RESERVE or (
            previous_protected is not None and protected < previous_protected
        ):
            proof_failures.setdefault(point.trade_date, "non_etf_cash_condition")
        previous_protected = protected
    if breach is not None:
        proof_failures[breach] = (
            "confirmed_drawdown_limit" if definite == breach else "possible_drawdown_limit"
        )
    failure = min(proof_failures, default=None)
    observed = [day for day in window.cohort if day <= last]
    required = [(review, opening) for review, opening in
                zip(window.all_sessions[first:], window.cohort, strict=False) if review <= last]
    if record and (not required or required[-1][0] != last):
        raise ValueError("the latest close has no registered next opening")
    if record and failure is not None and failure <= last:
        raise ValueError(f"the paper candidate stopped on {failure}: {proof_failures[failure]}")

    predecessor, missing, next_plan = None, None, None
    receipts = []
    points = {point.trade_date: point for point in result.equity_curve}
    sold = {trade.trade_date for trade in result.trades if trade.side == "sell"}
    for review, opening in required:
        if failure is not None and review >= failure:
            break
        quote_evidence = {d.isoformat(): asdict(proof) for d, proof in bar_proofs.items()
                          if d <= review}
        event_evidence = {d.isoformat(): asdict(proof) for d, proof in action_proofs.items()
                          if d <= review}
        snapshot = _snapshot(window.bars, window.actions, window.sessions, review)
        transfer = None
        if review in sold:
            transfer = transfer_terms(review, points[review], opening, rates)
        contracts = {
            "core_deposit": bank_contract(FIRST_OPEN, DEPOSIT_PRINCIPAL, review, rates),
            "full_year_deposit": bank_contract(FIRST_OPEN, DEPOSIT_PRINCIPAL + TRADING_CASH,
                                               review, rates),
        }
        if bank_transfer and bank_transfer.deposited <= review:
            contracts["exit_deposit"] = bank_contract(
                bank_transfer.deposited, bank_transfer.principal, review, rates,
            )
        elif transfer is not None:
            contracts["exit_deposit"] = bank_contract(transfer.deposited, transfer.principal,
                                                       review, rates)
        daily_plan = {
            "protocol": PROTOCOL, "registration_sha256": registration,
            "predecessor_sha256": predecessor, "review_date": review, "opening_date": opening,
            "review_inputs_sha256": snapshot["sha256"],
            "evidence_sha256": _digest(_json([quote_evidence, event_evidence])),
            "trade_orders": [asdict(order) for order in
                             result.closing_opening_orders.get(review, ())],
            "exit_signal": asdict(exit_) if exit_ and exit_.day == review else None,
            "cash_at_review": points[review].cash,
            "dividend_receivable_at_review": points[review].dividend_receivable,
            "bank_contracts": contracts,
            "planned_bank_transfer": asdict(transfer) if transfer else None,
        }
        available = max([
            session_settle_at(review),
            *(proof.published_at for d, proof in bar_proofs.items() if d <= review),
            *(proof.published_at for d, proof in action_proofs.items() if d <= review),
        ])
        path = receipt_dir / f"{review.isoformat()}.json"
        digest = _read_receipt(path, daily_plan, available, opening, window.now)
        if record and review == last:
            digest = _record_receipt(path, daily_plan, available, opening)
        if digest is None:
            if record:
                raise ValueError("an earlier close lacks a timely receipt")
            missing = opening
            if available <= window.now < _deadline(opening):
                next_plan = daily_plan
            break
        receipts.append({"review": review, "opening": opening, "sha256": digest})
        predecessor = digest

    qualified = [day for day in observed if (missing is None or day < missing)
                 and (failure is None or day <= failure)]
    if failure in qualified:
        status = ("risk_limit_breached" if failure == breach else "stress_assumption_failed")
    elif len(qualified) < len(observed):
        status = "retrospective_replay_missing_receipt"
    elif len(qualified) == CHECKPOINTS[-1]:
        status = "comparison_complete"
    elif qualified:
        status = "shadow_observation"
    else:
        status = "awaiting_first_open"
    return {
        "status": status, "observed_openings": len(observed), "qualified_openings": len(qualified),
        "sealed_daily_closes": len(receipts), "receipts": receipts, "next_plan_to_seal": next_plan,
        "first_missing_receipt_open": missing, "retrospective_risk_limit_day": breach,
        "confirmed_risk_limit_day": definite,
        "first_stopping_day": failure,
        "stopping_reason": proof_failures[failure] if failure else None,
        "comparisons_by_checkpoint": {n: book_values(curves, qualified[n - 1])
                                      if len(qualified) >= n else None for n in CHECKPOINTS},
        "qualified_comparison": book_values(curves, qualified[-1]) if qualified else {},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--register", action="store_true")
    mode.add_argument("--record-decision", action="store_true")
    arguments = parser.parse_args()
    try:
        with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
            connection.begin()
            report = observe(connection, now=datetime.now(SHANGHAI), register=arguments.register,
                             record=arguments.record_decision)
    except (ValueError, OSError, duckdb.Error) as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}))
        raise SystemExit(2) from None
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
