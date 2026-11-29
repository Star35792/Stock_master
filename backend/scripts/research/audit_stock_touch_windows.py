"""Challenge daily-low assumptions with a preserved minute price sample."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal

import duckdb

from app.config.settings import settings
from scripts.ingest.collect_baostock_execution_evidence import DATASET, SOURCE, Request
from scripts.research.audit_stock_quote_cutoffs import LIMIT, SHANGHAI, SYMBOL
from scripts.research.challenge_conditional_fill_paths import (
    BUY_BUDGET,
    INITIAL_CASH,
    LOT,
    Order,
    _fee,
)

SAMPLE_DATE = date(2026, 11, 27)
SAMPLE_ID = 11675
BAR_LENGTH = timedelta(minutes=5)
WINDOWS = (
    (time(9, 30), time(14, 57)),
    (time(10, 52), time(10, 56)),
    (time(9, 30), time(11, 12)),
    (time(13, 7), time(14, 57)),
    (time(13, 10), time(14, 57)),
    (time(13, 11), time(14, 57)),
)
HISTORICAL_SYMBOL = "601998.SH"
HISTORICAL_ORDERS = (
    (date(2026, 10, 8), 11693, "buy", Decimal("8.95")),
    (date(2026, 10, 15), 11694, "sell", Decimal("8.34")),
    (date(2026, 10, 16), 11695, "sell", Decimal("8.24")),
    (date(2026, 10, 19), 11696, "sell", Decimal("8.18")),
)
SHORT_WINDOW_SAMPLES = (
    ("002990.SZ", date(2026, 9, 28), 11720,
     ((date(2026, 9, 24), Decimal("52.13")), (date(2026, 9, 28), Decimal("53.12")))),
    ("002705.SZ", date(2026, 9, 29), 11721, ((date(2026, 9, 28), Decimal("11.65")),)),
)


@dataclass(frozen=True)
class MinuteBar:
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal | None = None


def _expected_endpoints(day: date) -> tuple[datetime, ...]:
    return tuple(datetime.combine(day, start, SHANGHAI) + BAR_LENGTH * step
                 for start in (time(9, 30), time(13)) for step in range(1, 25))


def _read_receipt(
    db: duckdb.DuckDBPyConnection, request: Request, snapshot_id: int, as_of: datetime,
) -> tuple[int, datetime, list[dict[str, str]]]:
    if as_of.utcoffset() is None:
        raise ValueError("an aware audit time is required")
    row = db.execute("""
        SELECT v.raw_payload, v.row_hash, b.id, b.request_params, b.finished_at
        FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
        WHERE v.id=? AND v.source_name=? AND v.dataset=? AND v.snapshot_date=?
          AND v.source_name=b.source_name AND v.dataset=b.dataset
          AND b.status='success' AND b.finished_at<?
    """, [snapshot_id, SOURCE, DATASET, request.end, as_of]).fetchone()
    if row is None:
        raise ValueError("sample receipt unavailable at the audit time")
    raw, digest, batch_id, request_meta, finished = row
    payload, meta = json.loads(raw), json.loads(request_meta)
    observed_at = datetime.fromisoformat(meta["observed_at_utc"])
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if sha256(canonical.encode()).hexdigest() != digest or meta["response_sha256"] != digest:
        raise ValueError("sample hash mismatch")
    if (
        observed_at.utcoffset() is None
        or not datetime.combine(request.end, time(15), SHANGHAI) <= observed_at <= finished
        or payload["error_code"] != "0" or payload["request"] != request.parameters()
        or payload["fields"] != request.fields.split(",")
    ):
        raise ValueError("sample receipt identity or clock mismatch")
    rows = [dict(zip(payload["fields"], values, strict=True)) for values in payload["rows"]]
    if not 1 <= len(rows) <= 64:
        raise ValueError("sample row count outside collection bounds")
    if any(row["code"] != request.vendor_code or row["adjustflag"] != "3"
           or not request.start <= date.fromisoformat(row["date"]) <= request.end for row in rows):
        raise ValueError("sample row identity mismatch")
    return batch_id, observed_at, rows


def _read_minutes(
    db: duckdb.DuckDBPyConnection, *, symbol: str, day: date, snapshot_id: int, as_of: datetime,
    include_amount: bool = False,
) -> tuple[int, list[MinuteBar]]:
    batch_id, _, rows = _read_receipt(db, Request(symbol, day, day, "5"), snapshot_id, as_of)
    bars = []
    for raw_bar in rows:
        end = datetime.strptime(raw_bar["time"], "%Y%m%d%H%M%S%f").replace(tzinfo=SHANGHAI)
        numbers = tuple(Decimal(raw_bar[key]) for key in ("open", "high", "low", "close", "volume"))
        if not all(n.is_finite() and n > 0 for n in numbers):
            raise ValueError("sample requires positive valid OHLC and volume")
        amount = Decimal(raw_bar["amount"]) if include_amount else None
        if amount is not None and (not amount.is_finite() or amount <= 0):
            raise ValueError("sample requires a positive valid amount")
        bar = MinuteBar(end, *numbers, amount)
        if min(bar.open, bar.close) < bar.low or max(bar.open, bar.close) > bar.high:
            raise ValueError("sample OHLC ordering mismatch")
        bars.append(bar)
    if tuple(bar.end for bar in bars) != _expected_endpoints(day):
        raise ValueError("sample minute labels are missing, duplicated or out of order")
    return batch_id, bars


def _market_daily(
    db: duckdb.DuckDBPyConnection, *, symbol: str, day: date, as_of: datetime, minimum_sources: int,
    include_amount: bool = False,
) -> list[tuple[Decimal, ...]]:
    amount_column = ", amount" if include_amount else ""
    return db.execute(f"""
        SELECT open, high, low, close, volume{amount_column} FROM market.daily_bar
        WHERE symbol=? AND trade_date=? AND security_type='stock' AND adjust_type='none'
          AND quality_status='trusted' AND source_count>=? AND is_suspect IS FALSE
          AND is_suspended IS FALSE
          AND created_at<? AND updated_at<?
    """, [symbol, day, minimum_sources, as_of, as_of]).fetchall()


def _daily_aggregate(bars: list[MinuteBar]) -> tuple[Decimal, ...]:
    return (bars[0].open, max(b.high for b in bars), min(b.low for b in bars),
            bars[-1].close, sum((b.volume for b in bars), Decimal(0)))


def read_sample(db: duckdb.DuckDBPyConnection, *, as_of: datetime) -> tuple[int, list[MinuteBar]]:
    batch_id, bars = _read_minutes(db, symbol=SYMBOL, day=SAMPLE_DATE,
                                   snapshot_id=SAMPLE_ID, as_of=as_of)
    daily = _market_daily(db, symbol=SYMBOL, day=SAMPLE_DATE, as_of=as_of, minimum_sources=2)
    if daily != [_daily_aggregate(bars)]:
        raise ValueError("sample lacks matching dual-source trusted OHLC and volume")
    return batch_id, bars


def detect(
    bars: list[MinuteBar], *, activate: datetime, expire: datetime, allow_equal: bool,
    limit: Decimal = LIMIT, side: Literal["buy", "sell"] = "buy",
) -> dict:
    """Classify nominal buckets for one fixed window, without inferring orders or fills."""
    if activate >= expire or activate.date() != expire.date():
        raise ValueError("expected a nonempty window on one local session")
    if side == "buy":
        touches = [b for b in bars if b.low < limit or (allow_equal and b.low == limit)]
    elif side == "sell":
        touches = [b for b in bars if b.high > limit or (allow_equal and b.high == limit)]
    else:
        raise ValueError("expected a buy or sell window")
    before = [b for b in touches if b.end < activate]
    after = [b for b in touches if b.end - BAR_LENGTH > expire]
    candidates = [b for b in touches if b not in before and b not in after]
    inside, boundary = [], []
    for bar in candidates:
        start = bar.end - BAR_LENGTH
        regular = bar.end.time() not in (time(9, 35), time(15))
        if activate < start and bar.end < expire and regular:
            inside.append(bar)
        else:
            boundary.append(bar)
    return {"before": before, "inside": inside, "boundary": boundary, "after": after}


def report(db: duckdb.DuckDBPyConnection, *, as_of: datetime) -> str:
    batch_id, bars = read_sample(db, as_of=as_of)
    lines = [
        "| 证券 | 样本日期 | 原始快照/批次 | 研究限价（元） | 口径 |",
        "| --- | --- | --- | ---: | --- |",
        f"| {SYMBOL} | {SAMPLE_DATE} | {SAMPLE_ID}/{batch_id} | {LIMIT} |"
        " 事后质检，按五分钟段末标签分析，端点重合保持未知 |",
        "",
        "| 窗口（北京时间） | 触价条件 | 生效前 | 窗口内 | 跨界或竞价混合 | 到期后 |"
        " 窗口判断 | 委托/成交 | 持仓 | 现金（元） |",
        "| --- | --- | ---: | --- | --- | ---: | --- | --- | --- | ---: |",
    ]
    for start, end in WINDOWS:
        for allow_equal in (True, False):
            result = detect(
                bars, activate=datetime.combine(SAMPLE_DATE, start, SHANGHAI),
                expire=datetime.combine(SAMPLE_DATE, end, SHANGHAI), allow_equal=allow_equal,
            )
            inside, boundary = result["inside"], result["boundary"]
            first = inside[0].end.strftime("%H:%M") if inside else "—"
            ambiguous = "、".join(b.end.strftime("%H:%M") for b in boundary) or "—"
            status = ("有触价桶" if inside else "先后不明" if boundary else "窗口无触价")
            lines.append(
                f"| {start:%H:%M} 至 {end:%H:%M} | {'<=' if allow_equal else '<'} {LIMIT} |"
                f" {len(result['before'])} | {len(inside)}，首个 {first} | {ambiguous} |"
                f" {len(result['after'])} | {status} | 0/0 | 空仓 | {INITIAL_CASH:.2f} |"
            )
    return "\n".join(lines)


def historical_report(db: duckdb.DuckDBPyConnection, *, as_of: datetime) -> str:
    lines = [
        "| 日期 | 证券 | 方向 | 限价 | 行情快照/批次 | 当日开盘 | 日线/分钟复核 |"
        " 活动窗（北京时间） | 严格越价桶 | 跨界或竞价混合 | 研究账本成交 |",
        "| --- | --- | --- | ---: | --- | ---: | --- | --- | --- | --- | ---: |",
    ]
    fields = ("开", "高", "低", "收", "成交量")
    for day, snapshot_id, side, limit in HISTORICAL_ORDERS:
        batch, bars = _read_minutes(db, symbol=HISTORICAL_SYMBOL, day=day,
                                    snapshot_id=snapshot_id, as_of=as_of)
        daily = _market_daily(db, symbol=HISTORICAL_SYMBOL, day=day, as_of=as_of,
                              minimum_sources=1)
        if len(daily) != 1:
            raise ValueError(f"expected one trusted market daily row for {HISTORICAL_SYMBOL} {day}")
        differing = [f"{field} {market:g}/{minute:g}" for field, market, minute in
                     zip(fields, daily[0], _daily_aggregate(bars), strict=True) if market != minute]
        check = "冲突，" + "；".join(differing) if differing else "OHLC 和股数吻合"
        for start in (time(9, 30), time(9, 35)):
            result = detect(bars, activate=datetime.combine(day, start, SHANGHAI),
                            expire=datetime.combine(day, time(14, 57), SHANGHAI),
                            allow_equal=False, limit=limit, side=side)
            inside = result["inside"]
            count = f"{len(inside)}，首个标签 {inside[0].end:%H:%M}" if inside else "0"
            boundary = "、".join(f"{bar.end:%H:%M}" for bar in result["boundary"]) or "—"
            lines.append(f"| {day} | {HISTORICAL_SYMBOL} | {'买' if side == 'buy' else '卖'} |"
                         f" {limit:.2f} | {snapshot_id}/{batch} | {daily[0][0]:.2f} | {check} |"
                         f" {start:%H:%M} 至 14:57 | {count} | {boundary} | 0 |")
    return "\n".join(lines)


def short_window_report(db: duckdb.DuckDBPyConnection, *, as_of: datetime) -> str:
    daily_rows, touch_rows = [], []
    fields = ("开", "高", "低", "收", "成交量", "成交额")
    for symbol, day, snapshot_id, scenarios in SHORT_WINDOW_SAMPLES:
        batch, bars = _read_minutes(db, symbol=symbol, day=day, snapshot_id=snapshot_id,
                                    as_of=as_of, include_amount=True)
        daily = _market_daily(db, symbol=symbol, day=day, as_of=as_of, minimum_sources=1,
                              include_amount=True)
        if len(daily) != 1:
            raise ValueError(f"expected one trusted market daily row for {symbol} {day}")
        minute = (*_daily_aggregate(bars), sum((b.amount for b in bars), Decimal(0)))
        differences = [f"{field} {market:g}/{aggregate:g}"
                       for field, market, aggregate in zip(fields, daily[0], minute, strict=True)
                       if market != aggregate]
        check = "；".join(differences) or "四价、股数与成交额一致"
        over = "均超预算" if LOT * min(daily[0][2], minute[2]) > BUY_BUDGET else "需按限价核预算"
        daily_rows.append(f"| {symbol} | {day} | {snapshot_id}/{batch} | {len(bars)} |"
                          f" {check} | {over} |")

        for target, limit in scenarios:
            order = Order("buy", symbol, LOT, limit, 0)
            reserve = LOT * limit + _fee(order, target, limit, LOT)
            for start in (time(9, 30), time(9, 35)):
                for allow_equal in (False, True):
                    result = detect(
                        bars, activate=datetime.combine(day, start, SHANGHAI),
                        expire=datetime.combine(day, time(14, 57), SHANGHAI),
                        allow_equal=allow_equal, limit=limit,
                    )
                    inside = result["inside"]
                    first = f"{inside[0].end:%H:%M}（{inside[0].low:.2f}）" if inside else "—"
                    bounds = "、".join(f"{bar.end:%H:%M}" for bar in result["boundary"]) or "—"
                    passes = "是" if reserve <= BUY_BUDGET else "否"
                    touch_rows.append(
                        f"| {target} | {symbol} | {limit:.2f} | {start:%H:%M} 至 14:57 |"
                        f" {'≤' if allow_equal else '<'} | {len(inside)} | {first} | {bounds} |"
                        f" {reserve:.2f} | {passes} |"
                    )
    return "\n".join([
        "| 证券 | 分钟样本日 | 快照/批次 | 桶数 | 日线／分钟差异 | 两源日低点一手本金 |",
        "| --- | --- | --- | ---: | --- | --- |",
        *daily_rows,
        "",
        "| 冻结目标日 | 证券 | 技术限价 | 活动时段 | 条件 | 窗口内桶 | 首个桶末及低点 |"
        " 边界桶 | 一手预留含费 | 符合预算 |",
        "| --- | --- | ---: | --- | --- | ---: | --- | --- | ---: | --- |",
        *touch_rows,
        "",
        f"研究账本为 {INITIAL_CASH:.2f} 元现金、空仓、零委托、零成交。",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--historical-diagnostic", action="store_true",
                       help="显示旧历史诊断路径的分钟越价与数据冲突")
    modes.add_argument("--short-window-diagnostic", action="store_true",
                       help="复算九月短窗首触样本、活动窗及一手预算")
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    args = parser.parse_args()
    options = {"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}
    with duckdb.connect(args.database, read_only=True, config=options) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        build_report = historical_report if args.historical_diagnostic else report
        if args.short_window_diagnostic:
            build_report = short_window_report
        print(build_report(db, as_of=datetime.now(SHANGHAI)))


if __name__ == "__main__":
    main()
