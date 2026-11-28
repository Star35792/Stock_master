"""Compare two shortlist sequences using only inputs visible at the decision cutoff."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import earliest_band_touch
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH, VALID_OPENS
from scripts.research.challenge_conditional_portfolio_drawdown import CENT
from scripts.research.freeze_stock_condition_candidates import (
    PICKS,
    SHANGHAI,
    Signals,
    _rank_signals,
    _sessions,
    _signal_pool,
    _size,
)

ELIGIBLE = "通过情景筛选"


def _valuation_rows(
    db: duckdb.DuckDBPyConnection, day: date, cutoff: datetime,
) -> dict[str, list[tuple]]:
    rows = defaultdict(list)
    for symbol, *row in db.execute("""
        SELECT symbol, id, close, pe_ttm, pb, currency,
               json_extract_string(raw_payload, '$._research_batch_id') IS NOT NULL
        FROM market.valuation_snapshot
        WHERE trade_date=? AND created_at<? AND updated_at<?
        ORDER BY symbol, id
    """, [day, cutoff, cutoff]).fetchall():
        rows[symbol].append(tuple(row))
    return rows


def _screen(signal: Signals, valuations: list[tuple], target: date) -> dict:
    result = {"symbol": signal.symbol, "close": signal.close,
              "technical_limit": signal.technical_limit, "valuation_ids": [],
              "valuation_cap": None, "scenario_limit": None, "day_three_floor": None,
              "earliest_touch": None, "stress_shares": 0, "approved_shares": 0}
    market = [row for row in valuations if not row[5]]
    matching = [row for row in market if row[1] == signal.close and row[4] == "CNY"]
    usable = [row for row in matching if row[2] is not None and row[3] is not None
              and row[2] > 0 and row[3] > 0]
    if not usable:
        if matching:
            reason = "缺正值 TTM PE 或 PB"
        elif market:
            reason = "收盘或币种不匹配"
        elif valuations:
            reason = "仅有隔离估值"
        else:
            reason = "截点无同日估值"
        return {**result, "reason": reason}

    # A same-close source reporting a loss or nonpositive book value needs reconciliation.
    if any((pe is not None and pe <= 0) or (pb is not None and pb <= 0)
           for _, _, pe, pb, _, _ in matching):
        return {**result, "reason": "同价估值存在非正值"}

    cap = min(min(close * 15 / pe, close * Decimal("1.5") / pb)
              for _, close, pe, pb, _, _ in usable).quantize(CENT, ROUND_DOWN)
    return {**result, **price_scenario(signal, cap, target),
            "valuation_ids": [row[0] for row in usable]}


def price_scenario(signal: Signals, cap: Decimal, target: date) -> dict:
    """Evaluate a supplied price cap against the ordinary-band and first-buy scenarios."""
    limit = min(cap, signal.technical_limit)
    result = {"valuation_cap": cap, "scenario_limit": limit, "day_three_floor": None,
              "earliest_touch": None, "stress_shares": 0}
    if limit < CENT:
        return {**result, "reason": "价格不足一分"}
    if signal.close % CENT:
        return {**result, "reason": "收盘价不符合一分价位情景"}
    earliest, floors = earliest_band_touch(signal.symbol, signal.close, limit,
                                           through=VALID_OPENS)
    result.update(earliest_touch=earliest, day_three_floor=floors[-1])
    if earliest is None:
        return {**result, "reason": "三日普通价带下不可达"}

    shares = _size(signal, limit, target)["stress_shares"]
    reason = ELIGIBLE if shares else "现金或压力预算不足一手"
    return {**result, "stress_shares": shares, "reason": reason}


def compare(db: duckdb.DuckDBPyConnection, execution: date, cutoff: datetime) -> dict:
    sessions = _sessions(db, execution, cutoff)
    signals, evidence, _, _ = _signal_pool(db, sessions, cutoff)
    chronological = [signal for signal in signals
                     if all(row[6] <= row[5] for row in evidence[signal.symbol])]
    original, _, _ = _rank_signals(signals)
    full, _, _ = _rank_signals(chronological)
    valuations = _valuation_rows(db, sessions[-1], cutoff)
    audits = {row.symbol: _screen(row, valuations.get(row.symbol, []), execution)
              for row in chronological}
    passed = [row for row in chronological if audits[row.symbol]["reason"] == ELIGIBLE]
    screened, _, _ = _rank_signals(passed)
    return {
        "signal_date": sessions[-1], "execution_date": execution, "cutoff": cutoff,
        "technical_pool": len(signals), "chronological_pool": len(full),
        "original_technical_four": [row.symbol for row in original[:PICKS]],
        "complete_price_windows": len(evidence),
        "excluded_by_reason": dict(sorted(Counter(
            row["reason"] for row in audits.values() if row["reason"] != ELIGIBLE
        ).items())),
        "screened_pool": len(passed),
        "rank_then_screen": [audits[row.symbol] for row in full[:PICKS]],
        "screen_then_rank": [audits[row.symbol] for row in screened[:PICKS]],
        "eligible_for_execution": False, "cash": INITIAL_CASH, "orders": [],
        "fills": [], "holdings": [],
    }


def _table(result: dict) -> str:
    lines = [
        "| 信号日 | 目标日 | 决策截点 | 完整量价窗口 | 技术池 | 血缘有序技术池 | 通过情景筛选 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
        f"| {result['signal_date']} | {result['execution_date']} | {result['cutoff'].isoformat()} |"
        f" {result['complete_price_windows']} | {result['technical_pool']} |"
        f" {result['chronological_pool']} | {result['screened_pool']} |",
        "", "| 技术池原前四（冻结诊断） | 血缘有序池中筛除原因 | 数量 |",
        "| --- | --- | ---: |",
    ]
    original = "、".join(result["original_technical_four"]) or "空"
    for reason, count in result["excluded_by_reason"].items() or [("—", 0)]:
        lines.append(f"| {original} | {reason} | {count} |")
    lines.extend([
        "", "| 对照顺序 | 标的 | 收盘 | 技术价 | 估值上限 | 情景限价 | 第三日下界 |"
        " 最早可达日 | 首单压力股数 | 模拟批准股数 | 估值行 ID | 结果 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for key, title in (("rank_then_screen", "先排前四再筛"),
                       ("screen_then_rank", "先筛再重排")):
        fields = ("symbol", "close", "technical_limit", "valuation_cap", "scenario_limit",
                  "day_three_floor", "earliest_touch", "stress_shares", "approved_shares",
                  "valuation_ids", "reason")
        rows = result[key] or [{"reason": "无候选", "stress_shares": 0, "approved_shares": 0}]
        for row in rows:
            cells = []
            for field in fields:
                value = row.get(field)
                cells.append(str(value) if value is not None else "—")
            lines.append(f"| {title} | " + " | ".join(cells) + " |")
    lines.extend([
        "", "| 活动委托 | 成交 | 持仓 | 可用现金 | 组合净值 | 执行资格 |",
        "| ---: | ---: | --- | ---: | ---: | --- |",
        f"| 0 | 0 | 空仓 | {result['cash']:,.2f} 元 | {result['cash']:,.2f} 元 | 待验证 |",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execution-date", type=date.fromisoformat, required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.as_of.utcoffset() is None or args.as_of > datetime.now(SHANGHAI):
        parser.error("--as-of requires a timezone offset and an elapsed cutoff")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        result = compare(db, args.execution_date, args.as_of)
    print(_table(result))


if __name__ == "__main__":
    main()
