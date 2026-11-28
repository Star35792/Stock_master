"""Stress a second one-lot buy while only one exit order can be active."""

from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
from itertools import permutations

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import EXECUTION_DAY
from scripts.research.audit_stock_valuation_coverage import audit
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
    serial_exit_envelope,
)
from scripts.research.compare_stock_condition_eligibility import ELIGIBLE
from scripts.research.freeze_stock_condition_candidates import REFUSALS, SHANGHAI


def challenge(rows: list[dict]) -> list[dict]:
    eligible = [row for row in rows if row["reason"] == ELIGIBLE]
    entries = {}
    for row in eligible:
        limit = row["scenario_limit"]
        order = Order("buy", row["symbol"], LOT, limit, VALID_OPENS - 1)
        debit = LOT * limit + _fee(order, EXECUTION_DAY, limit, LOT)
        entries[row["symbol"]] = (Position(row["symbol"], LOT, max(row["close"], limit)), debit)

    comparisons = []
    wait = VALID_OPENS + HOLD_SESSIONS - 1
    exit_debits = Decimal("5.01") * 2
    for first, second in permutations(eligible, 2):
        held, first_debit = entries[first["symbol"]]
        candidate, reserve = entries[second["symbol"]]
        cash = INITIAL_CASH - first_debit
        book = cash + held.close * held.quantity
        peak = max(INITIAL_CASH, book)
        fixed = pending_buy_envelope(
            (held,), candidate, cash=cash, peak=peak, reserved_cash=reserve, wait=wait,
            refusals=REFUSALS, exit_cash_debit_cap=exit_debits,
        )
        shared_peak = max(peak, book + candidate.close * candidate.quantity)
        shared = serial_exit_envelope(
            (held, candidate), cash=cash, peak=shared_peak,
            wait=wait, refusals=REFUSALS, exit_cash_debit_cap=reserve + exit_debits,
            shared_refusal_budget=True,
        )
        comparisons.append({
            "first": held.symbol, "second": candidate.symbol,
            "first_limit": first["scenario_limit"], "second_limit": second["scenario_limit"],
            "available_cash": cash, "second_reserve": reserve,
            "both_filled_cash": cash - reserve, "per_stock": fixed, "shared": shared,
            "approved_shares": 0,
        })
    return sorted(comparisons, key=lambda row: (row["per_stock"].drawdown_ceiling,
                                               row["first"], row["second"]))


def _table(rows: list[dict], cutoff: datetime) -> str:
    per_stock = sum(row["per_stock"].drawdown_ceiling < MAX_DRAWDOWN for row in rows)
    shared = sum(row["shared"].drawdown_ceiling < MAX_DRAWDOWN for row in rows)
    lines = [
        "| 审计截点 | 完成顺序 | 有序二股方案 | 每股 30 次拒卖通过数 | 合计 30 次拒卖通过数 |"
        " 模拟批准股数 | 委托／成交 | 持仓 | 实际研究现金 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |",
        f"| {cutoff.isoformat()} | 先买先退场 | {len(rows)} | {per_stock} | {shared} |"
        f" 0 | 0／0 | 空仓 | {INITIAL_CASH:,.2f} 元 |",
        "", "| 第一股（100 股） | 第二股（100 股） | 第一股限价 | 第二股限价 |"
        " 第一单后现金 | 第二单预留 | 假设两单成交后现金 |"
        " 每股 30 次压力上界 | 合计 30 次压力上界 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['first']} | {row['second']} | {row['first_limit']:.2f} |"
            f" {row['second_limit']:.2f} | {row['available_cash']:.2f} |"
            f" {row['second_reserve']:.2f} |"
            f" {row['both_filled_cash']:.2f} | {row['per_stock'].drawdown_ceiling:.4%} |"
            f" {row['shared'].drawdown_ceiling:.4%} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.as_of.utcoffset() is None or args.as_of > datetime.now(SHANGHAI):
        parser.error("--as-of requires a timezone offset and an elapsed cutoff")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        result = audit(db, args.as_of)
    print(_table(challenge(result["rows"]), args.as_of))


if __name__ == "__main__":
    main()
