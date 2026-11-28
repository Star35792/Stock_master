"""Compare stored bands with rule-derived bands in the frozen September scenarios."""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import duckdb

from app.config.settings import settings
from app.market.price_limit import derive_price_limits
from app.repositories.research_read import WarmResearchReadRepository
from scripts.ingest.collect_baostock_execution_evidence import SOURCE, Request
from scripts.research.audit_stock_touch_windows import _read_receipt
from scripts.research.challenge_conditional_fill_paths import (
    CASES,
    INITIAL_CASH,
    THROUGH,
    _plans,
    read_tape,
    replay,
)
from scripts.research.challenge_conditional_portfolio_drawdown import CENT
from scripts.research.challenge_stock_causal_second_buy import evaluate_second_buy
from scripts.research.freeze_stock_condition_candidates import REFUSALS, SHANGHAI

RECEIPTS = {
    "601298.SH": 11686, "601998.SH": 11687, "600803.SH": 11688, "605008.SH": 11689,
    "600886.SH": 11690, "600377.SH": 11691, "601328.SH": 11692,
}
PRICES = ("open", "high", "low", "close", "volume", "amount")


def inferred_band(
    bar: SimpleNamespace, raw: dict[str, str], prior_close: Decimal,
) -> tuple[Decimal, Decimal]:
    """Corroborate a diagnostic basis. The independent report has no limit fields."""
    if (raw["tradestatus"] != "1" or raw["isST"] != "0" or bar.is_suspended is not False
            or bar.source_name == SOURCE or bar.security_type != "stock"
            or (bar.special_treatment_status or "").strip().lower() not in {"normal", "none"}
            or bar.pre_close != prior_close or bar.pre_close != Decimal(raw["preclose"])
            or not prior_close.is_finite() or prior_close < CENT or prior_close % CENT
            or any(getattr(bar, key) != Decimal(raw[key]) for key in PRICES)):
        raise ValueError(f"independent daily evidence conflicts: {bar.symbol} {bar.trade_date}")
    up, down = derive_price_limits(
        bar.pre_close, symbol=bar.symbol, security_type="stock",
        special_treatment_status="normal", trade_date=bar.trade_date,
    )
    if up is None or down is None or not (
        down <= bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high <= up
    ):
        raise ValueError(f"day prices outside the inferred band: {bar.symbol} {bar.trade_date}")
    return up, down


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> str:
    start = min(CASES)
    captures = {}
    for symbol, snapshot in RECEIPTS.items():
        batch, observed, rows = _read_receipt(db, Request(symbol, start, THROUGH, "d"),
                                              snapshot, as_of)
        daily = {date.fromisoformat(row["date"]): row for row in rows}
        if len(daily) != len(rows):
            raise ValueError(f"duplicate daily evidence: {symbol}")
        captures[symbol] = (batch, observed, daily)

    versions = set(db.execute("""
        SELECT symbol, trade_date FROM market.daily_bar
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
          AND security_type='stock' AND adjust_type='none' AND quality_status='trusted'
          AND is_suspect IS FALSE AND is_suspended IS FALSE AND volume>0 AND amount>0
          AND created_at<=updated_at AND updated_at<?
    """, [list(RECEIPTS), start, THROUGH, as_of]).fetchall())
    repo = WarmResearchReadRepository(db)
    summary = [
        "| 信号日 | 独立日线核对 | 事后规则推导与缓存不同 | 诊断路径原数／复算数 | 账本一致 |"
        " 原始执行价带与状态 |",
        "| --- | ---: | ---: | ---: | --- | ---: |",
    ]
    changes = [
        "| 信号日 | 证券 | 执行日 | 昨收 | 缓存涨停／跌停 | 规则涨停／跌停 |"
        " 独立日线快照／批次 | 独立日线实收（北京时间） |",
        "| --- | --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for signal, rows in CASES.items():
        symbols = [row[0] for row in rows]
        tape = read_tape(repo, signal, symbols)
        observed_days = (signal, *tape.days)
        amended = dict(tape.bars)
        altered = 0
        for previous, day in zip(observed_days[:-1], observed_days[1:], strict=True):
            for symbol in symbols:
                key = (symbol, day)
                batch, clock, daily = captures[symbol]
                if (key not in versions or (symbol, previous) not in versions
                        or day not in daily or key not in tape.bars
                        or (symbol, previous) not in tape.bars):
                    raise ValueError(f"missing daily version or receipt: {symbol} {day}")
                bar = tape.bars[key]
                up, down = inferred_band(bar, daily[day], tape.bars[symbol, previous].close)
                if (up, down) == (bar.limit_up, bar.limit_down):
                    continue
                amended[key] = SimpleNamespace(**{**vars(bar), "limit_up": up, "limit_down": down})
                altered += 1
                changes.append(f"| {signal} | {symbol} | {day} | {bar.pre_close:.2f} |"
                               f" {bar.limit_up}／{bar.limit_down} | {up}／{down} |"
                               f" {RECEIPTS[symbol]}／{batch} | {clock.astimezone(SHANGHAI)} |")
        plans = _plans(rows, 3)
        options = dict(refusals=REFUSALS, second_buy=evaluate_second_buy)
        original = list(replay(tape, plans, **options))
        derived = list(replay(replace(tape, bars=amended), plans, **options))
        required = {(symbol, day) for symbol in symbols for day in tape.days}
        reported = repo.reported_execution_keys(start_date=signal, end_date=THROUGH,
                                                 symbols=symbols)
        count = len(required)
        matched = len(required & reported)
        same = "是" if original == derived else "否"
        summary.append(f"| {signal} | {count}/{count} | {altered} |"
                       f" {len(original)}／{len(derived)} | {same} | {matched}/{count} |")
    return "\n".join((*summary, "", *changes, "", "| 研究委托 | 成交 | 持仓 | 现金 |",
                      "| ---: | ---: | --- | ---: |", f"| 0 | 0 | 空仓 | {INITIAL_CASH:.2f} |"))


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        print(audit(db, datetime.now(SHANGHAI)))


if __name__ == "__main__":
    main()
