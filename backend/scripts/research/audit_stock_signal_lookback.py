"""Compare 10- and 20-return windows for the frozen November stock signal."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import ROUND_DOWN
from hashlib import sha256
from itertools import permutations
from statistics import median, pstdev

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import EXECUTION_DAY, ORIGINAL_FREEZE
from scripts.research.challenge_conditional_fill_paths import (
    HOLD_SESSIONS,
    INITIAL_CASH,
    LOT,
    VALID_OPENS,
    Order,
    _fee,
)
from scripts.research.challenge_conditional_portfolio_drawdown import (
    MAX_DRAWDOWN,
    Position,
    pending_buy_envelope,
)
from scripts.research.compare_stock_condition_eligibility import ELIGIBLE, _screen, _valuation_rows
from scripts.research.freeze_stock_condition_candidates import (
    _PRICE_ROWS,
    BOARD,
    CENT,
    MIN_AMOUNT,
    PICKS,
    REFUSALS,
    SHANGHAI,
    D,
    Signals,
    _rank_signals,
    _sessions,
    _size,
    _valuation,
    stock_board,
)

SHORT_SESSIONS = 11
HISTORICAL_OPENS = tuple(date(2026, 11, day) for day in range(24, 28))


def _price_history(db: duckdb.DuckDBPyConnection, sessions: tuple[date, ...], cutoff: datetime):
    prices = defaultdict(list)
    for row in db.execute(_PRICE_ROWS, {
        "start": sessions[0], "review": sessions[-1], "sessions": list(sessions), "as_of": cutoff,
    }).fetchall():
        if stock_board(row[0]) in BOARD:
            prices[row[0]].append(row)
    return prices


def _ordered_lineage(row: tuple) -> bool:
    _, _, _, _, _, updated_at, imported_at, *_, created_at, market_source, raw_source = row
    return market_source is not None and market_source == raw_source and (
        max(created_at, imported_at) <= updated_at
    )


def _signal(symbol: str, history: list[tuple]) -> Signals | None:
    # One initial close and one close per return. Liquidity uses those same return dates.
    amount = sum(row[3] for row in history[1:]) / (len(history) - 1)
    if amount < MIN_AMOUNT:
        return None
    closes = [row[2] for row in history]
    returns = [current / prior - 1 for prior, current in zip(closes[:-1], closes[1:], strict=True)]
    median_close = median(closes[-5:])
    limit = min(closes[-1] * D("0.99"), median_close).quantize(CENT, ROUND_DOWN)
    return Signals(symbol, closes[-1], closes[-1] / closes[0] - 1,
                   pstdev(returns), amount, median_close, limit)


def _complete_histories(
    prices: dict[str, list[tuple]], sessions: tuple[date, ...],
) -> dict[str, list[tuple]]:
    complete = {}
    for symbol, rows in prices.items():
        history = [row for row in rows if row[1] >= sessions[0]]
        if tuple(row[1] for row in history) == sessions:
            complete[symbol] = history
    return complete


def _action_symbols(
    db: duckdb.DuckDBPyConnection, sessions: tuple[date, ...], cutoff: datetime,
) -> set[str]:
    return {row[0] for row in db.execute("""
        SELECT DISTINCT symbol FROM market.corporate_action
        WHERE ex_date BETWEEN ? AND ? AND created_at<? AND updated_at<?
    """, [sessions[1], sessions[-1], cutoff, cutoff]).fetchall()}


def _history_digest(histories: dict[str, list[tuple]]) -> str:
    encoded = json.dumps(histories, sort_keys=True, default=str, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def _window(db, prices, sessions, cutoff, execution) -> tuple[dict, dict[str, Signals]]:
    signal_date = sessions[-1]
    complete = _complete_histories(prices, sessions)
    actions = _action_symbols(db, sessions, cutoff)
    auction_by_day = {
        day: datetime.combine(next_open, time(9, 15), SHANGHAI)
        for day, next_open in zip(sessions, (*sessions[1:], execution), strict=True)
    }
    valuations = _valuation_rows(db, signal_date, cutoff)
    technical, chronological = {}, {}
    counts, late = Counter(), Counter()
    for symbol, history in complete.items():
        ordered = all(_ordered_lineage(row) for row in history)
        counts["complete_ordered"] += ordered
        # A recovered bar can be available for this freeze while missing its own next open.
        if ordered:
            late_days = [row[1] for row in history if row[5] >= auction_by_day[row[1]]]
            late.update(late_days)
            counts["complete_at_every_next_open"] += not late_days
        if symbol in actions:
            counts["excluded_known_action"] += 1
            continue
        score = _signal(symbol, history)
        if score is None:
            counts["excluded_liquidity"] += 1
            continue
        technical[symbol] = score
        if ordered:
            chronological[symbol] = score

    verdicts = Counter(_screen(row, valuations.get(symbol, []), execution)["reason"]
                       for symbol, row in chronological.items())
    ranked, _, _ = _rank_signals(list(technical.values()))
    strict_ranked, _, _ = _rank_signals(list(chronological.values()))
    top = []
    for score in ranked[:PICKS]:
        symbol = score.symbol
        matching = _valuation(db, symbol, {row[1]: row[2] for row in complete[symbol]},
                              cutoff, signal_date)
        stress = _size(score, score.technical_limit, execution)
        top.append({
            "symbol": symbol, "close": score.close, "return": score.return_20,
            "daily_volatility": score.volatility_20, "mean_daily_amount": score.amount_mean_20,
            "technical_limit": score.technical_limit,
            "ordered_lineage": symbol in chronological,
            "matching_recent_valuation_rows": len(matching),
            "technical_only_stress_shares": stress["stress_shares"],
            "technical_only_tested_shares": stress["tested_shares"],
            "technical_only_drawdown_ceiling": stress["stress_drawdown_ceiling"],
        })
    return {
        "execution": execution, "cutoff": cutoff.isoformat(), "sessions": sessions,
        "signal_date_price_rows": sum(row[1] == signal_date for rows in prices.values()
                                      for row in rows),
        "complete": len(complete), "complete_price_sha256": _history_digest(complete),
        "complete_ordered": counts["complete_ordered"],
        "complete_at_every_next_open": counts["complete_at_every_next_open"],
        "late_ordered_rows_by_session": {
            day.isoformat(): count for day, count in sorted(late.items())
        },
        "excluded_known_action": counts["excluded_known_action"],
        "excluded_liquidity": counts["excluded_liquidity"],
        "technical_ranked": len(technical), "ordered_ranked": len(chronological),
        "valuation_screen": dict(sorted(verdicts.items())),
        "valuation_scenario_passed": verdicts[ELIGIBLE],
        "top_technical": top,
        "top_ordered": [row.symbol for row in strict_ranked[:PICKS]],
    }, technical


def _pair_stress(top: list[dict]) -> list[dict]:
    # Fixed first-entry technical-price scenario from the existing one-active-order model.
    # A pair is eligible for this calculation only when both can fit one lot in isolation.
    entries = {}
    for row in top:
        if not row["ordered_lineage"] or row["technical_only_stress_shares"] < LOT:
            continue
        symbol, limit = row["symbol"], row["technical_limit"]
        order = Order("buy", symbol, LOT, limit, VALID_OPENS - 1)
        debit = LOT * limit + _fee(order, EXECUTION_DAY, limit, LOT)
        entries[symbol] = (Position(symbol, LOT, max(row["close"], limit)), debit)

    results = []
    for first, second in permutations(entries, 2):
        held, debit = entries[first]
        candidate, reserve = entries[second]
        cash = INITIAL_CASH - debit
        envelope = pending_buy_envelope(
            (held,), candidate, cash=cash, peak=max(INITIAL_CASH, cash + held.close * LOT),
            reserved_cash=reserve, wait=VALID_OPENS + HOLD_SESSIONS - 1, refusals=REFUSALS,
            exit_cash_debit_cap=D("5.01") * 2,
        )
        results.append({"held": first, "pending": second, "shares_each": LOT,
                        "drawdown_ceiling": envelope.drawdown_ceiling,
                        "passes": envelope.drawdown_ceiling < MAX_DRAWDOWN})
    return results


def audit(db: duckdb.DuckDBPyConnection) -> dict:
    sessions = _sessions(db, EXECUTION_DAY, ORIGINAL_FREEZE)
    prices = _price_history(db, sessions, ORIGINAL_FREEZE)
    full, full_signals = _window(db, prices, sessions, ORIGINAL_FREEZE, EXECUTION_DAY)
    short, short_signals = _window(db, prices, sessions[-SHORT_SESSIONS:], ORIGINAL_FREEZE,
                                   EXECUTION_DAY)
    common = sorted(full_signals.keys() & short_signals.keys())
    common_top = []
    for signals in (full_signals, short_signals):
        ranked, _, _ = _rank_signals([signals[symbol] for symbol in common])
        common_top.append([row.symbol for row in ranked[:PICKS]])
    earlier = []
    for day in HISTORICAL_OPENS:
        cutoff = datetime.combine(day, time(9, 15), SHANGHAI) - timedelta(microseconds=1)
        lookback = _sessions(db, day, cutoff)[-SHORT_SESSIONS:]
        report, _ = _window(db, _price_history(db, lookback, cutoff), lookback, cutoff, day)
        earlier.append(report)
    return {
        "status": "research_only", "20_returns": full, "10_returns": short,
        "common_technical_pool": len(common), "common_top_20": common_top[0],
        "common_top_10": common_top[1], "earlier_10_returns": earlier,
        "technical_only_pair_stress": _pair_stress(short["top_technical"]),
        "execution_eligible": False, "approved_shares": 0, "cash": INITIAL_CASH,
        "orders": [], "fills": [], "holdings": [],
    }


def main() -> None:
    options = {
        "threads": 2, "memory_limit": "1800MB", "temp_directory": "",
        "preserve_insertion_order": "false",
    }
    with duckdb.connect(settings.metadata_db_path, read_only=True, config=options) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        result = audit(db)
    print(json.dumps(result, indent=2, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
