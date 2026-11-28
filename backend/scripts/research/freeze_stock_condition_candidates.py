"""Freeze preliminary stock candidates before the next shared Shanghai/Shenzhen auction."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from statistics import median, pstdev
from zoneinfo import ZoneInfo

import duckdb

from app.config.settings import settings
from app.market.stock_board import StockBoard, stock_board
from scripts.research.challenge_conditional_fill_paths import (
    BUY_BUDGET,
    HOLD_SESSIONS,
    INITIAL_CASH,
    LOT,
    VALID_OPENS,
    Order,
    _fee,
)
from scripts.research.challenge_conditional_portfolio_drawdown import (
    CENT,
    MAX_DRAWDOWN,
    Position,
    pending_buy_envelope,
)

D = Decimal
SHANGHAI = ZoneInfo("Asia/Shanghai")
BOARD = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
LOOKBACK = 21
PICKS = 4
MIN_AMOUNT = D(50_000_000)
REFUSALS = 30
STRATEGY = "main_board_momentum_low_vol_condition_v1"

_PRICE_ROWS = """
SELECT m.symbol, m.trade_date, m.close, m.amount, m.selected_raw_id, m.updated_at, r.imported_at,
       m.open, m.high, m.low, m.volume, m.created_at, m.source_name, r.source_name
FROM market.daily_bar m JOIN raw.daily_bar r
  ON r.id=m.selected_raw_id AND r.symbol=m.symbol AND r.trade_date=m.trade_date
  AND r.security_type=m.security_type AND r.adjust_type=m.adjust_type
  AND r.open=m.open AND r.high=m.high AND r.low=m.low AND r.close=m.close
  AND r.volume=m.volume AND r.amount=m.amount
WHERE m.trade_date BETWEEN $start AND $review AND m.trade_date IN (SELECT unnest($sessions))
  AND m.security_type='stock' AND m.adjust_type='none' AND m.quality_status='trusted'
  AND m.is_suspect IS FALSE AND m.is_suspended IS FALSE
  AND m.close>0 AND m.volume>0 AND m.amount>0
  AND r.imported_at >= timezone('Asia/Shanghai', m.trade_date::TIMESTAMP + interval '15:30')
  AND m.created_at < $as_of AND m.updated_at < $as_of AND r.imported_at < $as_of
ORDER BY m.symbol, m.trade_date
"""


@dataclass(frozen=True)
class Signals:
    symbol: str
    close: Decimal
    return_20: Decimal
    volatility_20: Decimal
    amount_mean_20: Decimal
    median_close_5: Decimal
    technical_limit: Decimal


def _sessions(
    db: duckdb.DuckDBPyConnection, execution: date, as_of: datetime,
) -> tuple[date, ...]:
    if as_of.utcoffset() is None:
        raise ValueError("an actual, timezone-aware freeze time is required")
    rows = db.execute("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND is_open AND trade_date<=?
        QUALIFY row_number() OVER (PARTITION BY exchange ORDER BY trade_date DESC) <= ?
        ORDER BY trade_date
    """, [execution, LOOKBACK + 1]).fetchall()
    sh = tuple(day for exchange, day in rows if exchange == "SH")
    sz = tuple(day for exchange, day in rows if exchange == "SZ")
    if sh != sz or len(sh) != LOOKBACK + 1 or sh[-1] != execution:
        raise ValueError("need the same complete Shanghai/Shenzhen calendar including target open")
    if not datetime.combine(sh[-2], time(15, 30), SHANGHAI) < as_of < datetime.combine(
        execution, time(9, 15), SHANGHAI,
    ):
        raise ValueError("freeze must occur between the completed signal close and target 09:15")
    return sh[:-1]


def _average_ranks(
    signals: list[Signals], *, factor: str, descending: bool,
) -> dict[str, Decimal]:
    ordered = sorted(signals, key=lambda row: getattr(row, factor), reverse=descending)
    ranks = {}
    first = 1
    for _, equal in groupby(ordered, key=lambda row: getattr(row, factor)):
        group = tuple(equal)
        rank = D(2 * first + len(group) - 1) / 2
        ranks.update((row.symbol, rank) for row in group)
        first += len(group)
    return ranks


def _valuation(
    db: duckdb.DuckDBPyConnection, symbol: str, closes: dict[date, Decimal],
    as_of: datetime, review: date,
) -> list[dict]:
    rows = db.execute("""
        SELECT id, trade_date, source_name, close, pe_ttm, pb
        FROM market.valuation_snapshot
        WHERE symbol=? AND trade_date BETWEEN ? AND ? AND currency='CNY'
          AND close>0 AND pe_ttm>0 AND pb>0 AND created_at<? AND updated_at<?
          AND json_extract_string(raw_payload, '$._research_batch_id') IS NULL
        ORDER BY trade_date DESC, source_name, id
    """, [symbol, review - timedelta(days=7), review, as_of, as_of]).fetchall()
    matches = [row for row in rows if closes.get(row[1]) == row[3]]
    return [
        {"id": row_id, "date": day, "source": source, "price": close, "pe_ttm": pe,
         "pb": pb, "limit": min(close * 15 / pe, close * D("1.5") / pb)}
        for row_id, day, source, close, pe, pb in matches if day == matches[0][1]
    ]


def _size(row: Signals, limit: Decimal, execution: date) -> dict:
    result = {"budget_shares": 0, "stress_shares": 0, "tested_shares": 0,
              "stress_drawdown_ceiling": None, "reserve_at_stress_size": D(0)}
    if limit < CENT:
        return result
    starting_shares = int(BUY_BUDGET / limit) // LOT * LOT
    risk_base = max(row.close, limit).quantize(CENT, ROUND_CEILING)
    for shares in range(starting_shares, 0, -LOT):
        order = Order("buy", row.symbol, shares, limit, VALID_OPENS - 1)
        reserve = shares * limit + _fee(order, execution, limit, shares)
        if reserve > BUY_BUDGET:
            continue
        if not result["budget_shares"]:
            result["budget_shares"] = shares
        scenario = pending_buy_envelope(
            (), Position(row.symbol, shares, risk_base), cash=INITIAL_CASH,
            peak=INITIAL_CASH, reserved_cash=reserve, wait=VALID_OPENS + HOLD_SESSIONS - 1,
            refusals=REFUSALS, exit_cash_debit_cap=D("5.01") * (shares // LOT),
        )
        result.update(tested_shares=shares, stress_drawdown_ceiling=scenario.drawdown_ceiling)
        if scenario.drawdown_ceiling < MAX_DRAWDOWN:
            result.update(stress_shares=shares, reserve_at_stress_size=reserve)
            break
    return result


def _signal_pool(
    db: duckdb.DuckDBPyConnection, sessions: tuple[date, ...], as_of: datetime,
) -> tuple[list[Signals], dict[str, list[tuple]], int, int]:
    review = sessions[-1]
    prices = defaultdict(list)
    for row in db.execute(_PRICE_ROWS, {
        "start": sessions[0], "review": review, "sessions": list(sessions), "as_of": as_of,
    }).fetchall():
        if stock_board(row[0]) in BOARD:
            prices[row[0]].append(row)
    actions = {row[0] for row in db.execute("""
        SELECT DISTINCT symbol FROM market.corporate_action
        WHERE ex_date BETWEEN ? AND ? AND created_at<? AND updated_at<?
    """, [sessions[1], review, as_of, as_of]).fetchall()}

    complete = {symbol: rows for symbol, rows in prices.items()
                if tuple(row[1] for row in rows) == sessions}
    signals = []
    low_amount = known_actions = 0
    for symbol, rows in complete.items():
        if symbol in actions:
            known_actions += 1
            continue
        amount = sum(row[3] for row in rows[1:]) / 20
        if amount < MIN_AMOUNT:
            low_amount += 1
            continue
        close = [row[2] for row in rows]
        returns = [
            current / prior - 1 for prior, current in zip(close[:-1], close[1:], strict=True)
        ]
        median_close = median(close[-5:])
        limit = min(close[-1] * D("0.99"), median_close).quantize(CENT, ROUND_DOWN)
        signals.append(Signals(symbol, close[-1], close[-1] / close[0] - 1,
                               pstdev(returns), amount, median_close, limit))
    return signals, complete, low_amount, known_actions


def _rank_signals(
    signals: list[Signals],
) -> tuple[list[Signals], dict[str, Decimal], dict[str, Decimal]]:
    momentum = _average_ranks(signals, factor="return_20", descending=True)
    vol = _average_ranks(signals, factor="volatility_20", descending=False)
    ordered = sorted(signals, key=lambda s: (momentum[s.symbol] + vol[s.symbol], s.symbol))
    return ordered, momentum, vol


def freeze(db: duckdb.DuckDBPyConnection, execution: date, as_of: datetime) -> dict:
    sessions = _sessions(db, execution, as_of)
    review = sessions[-1]
    signals, complete, low_amount, known_actions = _signal_pool(db, sessions, as_of)
    ordered, momentum, vol = _rank_signals(signals)
    candidates = []
    for rank, signal in enumerate(ordered[:PICKS], 1):
        valuations = _valuation(
            db, signal.symbol, {row[1]: row[2] for row in complete[signal.symbol]}, as_of, review,
        )
        evaluated = min(
            (row["limit"] for row in valuations), default=signal.technical_limit,
        )
        limit = min(signal.technical_limit, evaluated).quantize(CENT, ROUND_DOWN)
        size = _size(signal, limit, execution)
        missing = ["target_session_status_unproven", "target_preopen_bands_unproven"]
        missing.append("valuation_source_unverified" if valuations else "valuation_inputs_missing")
        if not size["stress_shares"]:
            missing.append("zero_shares_under_cash_or_stress_budget")
        candidates.append({
            **asdict(signal), "rank": rank, "momentum_rank": momentum[signal.symbol],
            "volatility_rank": vol[signal.symbol], "valuation_inputs": valuations,
            "scenario_limit": limit, **size, "blocked_by": missing, "approved_shares": 0,
        })
    evidence = json.dumps(complete, sort_keys=True, default=str, separators=(",", ":")).encode()
    return {
        "strategy": STRATEGY, "freeze_started_at": as_of.isoformat(), "execution_date": execution,
        "sessions": sessions, "complete_price_sources": len(complete),
        "complete_with_chronological_selected_raw": sum(
            all(row[5] >= row[6] for row in rows) for rows in complete.values()
        ),
        "selected_raw_first_seen_after_market_update": sum(
            row[5] < row[6] for rows in complete.values() for row in rows
        ),
        "excluded_known_corporate_action": known_actions, "excluded_low_amount": low_amount,
        "ranked_price_candidates": len(signals),
        "complete_price_sha256": sha256(evidence).hexdigest(),
        "rules": {"lookback": LOOKBACK, "maximum_candidates": PICKS,
                  "minimum_daily_amount": MIN_AMOUNT, "per_order_budget": BUY_BUDGET,
                  "peak_drawdown_limit": MAX_DRAWDOWN, "buy_valid_sessions": VALID_OPENS,
                  "minimum_holding_sessions": HOLD_SESSIONS, "stress_refusals": REFUSALS},
        "pit_verified": False, "execution_eligible": False,
        "candidates": candidates, "cash": INITIAL_CASH, "orders": [], "holdings": [],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execution-date", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        result = freeze(db, args.execution_date, datetime.now(SHANGHAI))
    finished = datetime.now(SHANGHAI)
    if finished >= datetime.combine(args.execution_date, time(9, 15), SHANGHAI):
        raise ValueError("freeze finished after the pre-auction cutoff")
    result["freeze_finished_at"] = finished.isoformat()
    result["research_script_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
    canonical = json.dumps(result, sort_keys=True, default=str, separators=(",", ":")).encode()
    result["freeze_sha256"] = sha256(canonical).hexdigest()
    print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    main()
