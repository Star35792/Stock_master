"""Challenge daily-low assumptions with a preserved minute price sample."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256

import duckdb

from app.config.settings import settings
from scripts.ingest.collect_baostock_execution_evidence import DATASET, SOURCE, Request
from scripts.research.audit_stock_quote_cutoffs import LIMIT, SHANGHAI, SYMBOL
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH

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


@dataclass(frozen=True)
class MinuteBar:
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def _expected_endpoints(day: date) -> tuple[datetime, ...]:
    return tuple(datetime.combine(day, start, SHANGHAI) + BAR_LENGTH * step
                 for start in (time(9, 30), time(13)) for step in range(1, 25))


def read_sample(db: duckdb.DuckDBPyConnection, *, as_of: datetime) -> tuple[int, list[MinuteBar]]:
    if as_of.utcoffset() is None:
        raise ValueError("an aware audit time is required")
    row = db.execute("""
        SELECT v.raw_payload, v.row_hash, b.id, b.request_params, b.finished_at
        FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
        WHERE v.id=? AND v.source_name=? AND v.dataset=? AND v.snapshot_date=?
          AND v.source_name=b.source_name AND v.dataset=b.dataset
          AND b.status='success' AND b.finished_at<?
    """, [SAMPLE_ID, SOURCE, DATASET, SAMPLE_DATE, as_of]).fetchone()
    if row is None:
        raise ValueError("sample receipt unavailable at the audit time")
    raw, digest, batch_id, request_meta, finished = row
    payload, meta = json.loads(raw), json.loads(request_meta)
    request = Request(SYMBOL, SAMPLE_DATE, SAMPLE_DATE, "5")
    observed_at = datetime.fromisoformat(meta["observed_at_utc"])
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if sha256(canonical.encode()).hexdigest() != digest or meta["response_sha256"] != digest:
        raise ValueError("sample hash mismatch")
    if (
        observed_at.utcoffset() is None
        or not datetime.combine(SAMPLE_DATE, time(15), SHANGHAI) <= observed_at <= finished
        or payload["error_code"] != "0" or payload["request"] != request.parameters()
        or payload["fields"] != request.fields.split(",")
    ):
        raise ValueError("sample receipt identity or clock mismatch")

    bars = []
    for values in payload["rows"]:
        raw_bar = dict(zip(payload["fields"], values, strict=True))
        end = datetime.strptime(raw_bar["time"], "%Y%m%d%H%M%S%f").replace(tzinfo=SHANGHAI)
        if (
            raw_bar["date"] != str(SAMPLE_DATE)
            or raw_bar["code"] != request.vendor_code or raw_bar["adjustflag"] != "3"
        ):
            raise ValueError("minute bar identity mismatch")
        numbers = tuple(Decimal(raw_bar[key]) for key in ("open", "high", "low", "close", "volume"))
        if not all(n.is_finite() and n > 0 for n in numbers):
            raise ValueError("sample requires positive valid OHLC and volume")
        bar = MinuteBar(end, *numbers)
        if min(bar.open, bar.close) < bar.low or max(bar.open, bar.close) > bar.high:
            raise ValueError("sample OHLC ordering mismatch")
        bars.append(bar)
    if tuple(bar.end for bar in bars) != _expected_endpoints(SAMPLE_DATE):
        raise ValueError("sample minute labels are missing, duplicated or out of order")
    daily = db.execute("""
        SELECT open, high, low, close, volume FROM market.daily_bar
        WHERE symbol=? AND trade_date=? AND security_type='stock' AND adjust_type='none'
          AND quality_status='trusted' AND source_count>=2 AND is_suspect IS FALSE
          AND is_suspended IS FALSE
          AND created_at<? AND updated_at<?
    """, [SYMBOL, SAMPLE_DATE, as_of, as_of]).fetchall()
    aggregate = (bars[0].open, max(b.high for b in bars), min(b.low for b in bars),
                 bars[-1].close, sum(b.volume for b in bars))
    if daily != [aggregate]:
        raise ValueError("sample lacks matching dual-source trusted OHLC and volume")
    return batch_id, bars


def detect(
    bars: list[MinuteBar], *, activate: datetime, expire: datetime, allow_equal: bool,
) -> dict:
    """Classify nominal buckets for one fixed window, without inferring orders or fills."""
    if activate >= expire or activate.date() != expire.date():
        raise ValueError("expected a nonempty window on one local session")
    touches = [b for b in bars if b.low < LIMIT or (allow_equal and b.low == LIMIT)]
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


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        print(report(db, as_of=datetime.now(SHANGHAI)))


if __name__ == "__main__":
    main()
