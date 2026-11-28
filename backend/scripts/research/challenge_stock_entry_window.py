"""Compare holding age and a second condition order's buy window on fixed issuer prices."""

from __future__ import annotations

import argparse
from datetime import datetime
from itertools import product

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import earliest_band_touch
from scripts.research.challenge_conditional_fill_paths import (
    HOLD_SESSIONS,
    INITIAL_CASH,
    LOT,
    VALID_OPENS,
)
from scripts.research.challenge_conditional_portfolio_drawdown import MAX_DRAWDOWN, Position
from scripts.research.challenge_stock_drawdown_path import (
    ExitPosition,
    _issuer_prices,
    _pair_bounds,
    replay_deadlines,
)
from scripts.research.challenge_stock_second_buy import challenge
from scripts.research.freeze_stock_condition_candidates import REFUSALS, SHANGHAI

WINDOWS = tuple(range(1, VALID_OPENS + 1))
HANDOVERS = (0, 1, 2)
REVIEW_AGE = 2
REVIEW_WINDOW = 2


def evaluate(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    quotes = {row["symbol"]: row["close"] for row in rows}
    cases = challenge(rows)
    matrix = []
    details = []
    for age, window in product(range(HOLD_SESSIONS - 1), WINDOWS):
        feasible = 0
        passes = [0] * len(HANDOVERS)
        deadlines = [replay_deadlines(REFUSALS, first_age=age, buy_valid_opens=window,
                                      missed_handover_opens=delay) for delay in HANDOVERS]
        for case in cases:
            first, second = case["first"], case["second"]
            first_touch, _ = earliest_band_touch(second, quotes[second], case["second_limit"],
                                                  through=window)
            bounds = []
            if first_touch is not None:
                feasible += 1
                positions = tuple(Position(symbol, LOT, quotes[symbol])
                                  for symbol in (first, second))
                for i, ends in enumerate(deadlines):
                    legs = tuple(ExitPosition(p, end)
                                 for p, end in zip(positions, ends, strict=True))
                    _, intraday = _pair_bounds(case, legs)
                    bounds.append(intraday.ceiling)
                    passes[i] += intraday.ceiling < MAX_DRAWDOWN
            if (age, window) == (REVIEW_AGE, REVIEW_WINDOW):
                details.append({**case, "possible_day": first_touch, "intraday_bounds": bounds})
        matrix.append({"age": age, "valid": window, "cases": len(cases), "feasible": feasible,
                       "passes": passes, "deadlines": deadlines})
    return matrix, details


def _table(matrix: list[dict], details: list[dict], cutoff: datetime) -> str:
    lines = [
        "| 首股上一收盘持有年龄 | 第二单有效开盘数 | 次单理论可达 |"
        " 交接漏 0／1／2 开盘时盘中上界低于 30% | 对应最迟退出开盘 |",
        "| ---: | ---: | ---: | ---: | --- |",
    ]
    for row in matrix:
        passes = "／".join(str(count) for count in row["passes"])
        deadlines = "、".join(f"{a}/{b}" for a, b in row["deadlines"])
        lines.append(f"| {row['age']} | {row['valid']} | {row['feasible']}/{row['cases']} |"
                     f" {passes} | {deadlines} |")
    lines.extend([
        "", f"| 首股持有年龄 {REVIEW_AGE}，第一股 | 第二股 | 首股成本情景／次单限价 | 最早触及日 |"
        " 模型两笔成交现金 | 漏 0／1／2 开盘的盘中上界 | 批准股数 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in details:
        bounds = "／".join(f"{value:.4%}" for value in row["intraday_bounds"]) or "—"
        lines.append(f"| {row['first']} | {row['second']} | {row['first_limit']:.2f}／"
                     f"{row['second_limit']:.2f} | {row['possible_day'] or '—'} |"
                     f" {row['both_filled_cash']:.2f} | {bounds} | 0 |")
    lines.extend([
        "", "| 证据截点 | 最多活动委托 | 已产生委托／成交 | 持仓 | 现金 |",
        "| --- | ---: | ---: | --- | ---: |",
        f"| {cutoff.isoformat()} | 1 | 0／0 | 空仓 | {INITIAL_CASH:,.2f} 元 |",
    ])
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
        rows = _issuer_prices(db, args.as_of)
    matrix, details = evaluate(rows)
    print(_table(matrix, details, args.as_of))


if __name__ == "__main__":
    main()
