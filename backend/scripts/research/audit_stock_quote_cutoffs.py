"""Probe two receipt deadlines for a frozen stock condition. Read-only research."""

from __future__ import annotations

import argparse
import json
from base64 import b64decode
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256

import duckdb

from app.config.settings import settings
from scripts.ingest.collect_tencent_stock_bands import (
    DATASET,
    OPENING_AUCTION,
    SHANGHAI,
    SOURCE,
    parse_bands,
)
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH

SYMBOL = "600015.SH"
LIMIT = Decimal("6.75")
QUANTITY = 100
FROZEN_SESSIONS = (date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2))
CONTINUOUS = time(9, 30)


def _observations(db: duckdb.DuckDBPyConnection, day: date, as_of: datetime) -> list[dict]:
    rows = db.execute("""
        SELECT v.id, c.id, v.raw_payload, v.row_hash,
            c.request_params->>'observed_at_utc', c.finished_at
        FROM raw.import_batch c JOIN raw.vendor_snapshot v
          ON v.id=TRY_CAST(c.request_params->>'snapshot_id' AS BIGINT)
         AND v.batch_id=TRY_CAST(c.request_params->>'source_batch_id' AS BIGINT)
         AND v.dataset=c.dataset AND v.source_name=c.source_name
        WHERE c.source_name=? AND c.dataset=? AND v.snapshot_date=?
          AND json_extract_string(c.request_params, '$.trade_date')=CAST(? AS VARCHAR)
          AND c.status IN ('success', 'partial') AND c.finished_at<?
        ORDER BY c.finished_at, c.id
    """, [SOURCE, DATASET, day, day, as_of]).fetchall()
    observed_quotes = []
    for snapshot, batch, raw, digest, received, finished in rows:
        if received is None:
            continue
        capture = datetime.fromisoformat(received)
        if capture.utcoffset() is None or not capture <= finished < as_of:
            continue
        payload = json.loads(raw)
        if sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() != digest:
            raise ValueError(f"quote snapshot {snapshot} payload hash mismatch")
        if SYMBOL not in payload["symbols"]:
            continue
        content = b64decode(payload["response_base64"], validate=True)
        if sha256(content).hexdigest() != payload["body_sha256"]:
            raise ValueError(f"quote snapshot {snapshot} response hash mismatch")
        quote = parse_bands(
            content, observed_at=capture, trade_date=day, codes={"sh600015": SYMBOL},
        )[SYMBOL]
        if quote["status"] == "same_session":
            observed_quotes.append({
                **quote, "captured_at": capture, "batch_marker": finished,
                "snapshot_id": snapshot, "capture_batch_id": batch,
            })
    return observed_quotes


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> list[dict]:
    if as_of.utcoffset() is None:
        raise ValueError("an aware observation timestamp is required")
    report = []
    for day in FROZEN_SESSIONS:
        opened = db.execute("""
            SELECT is_open FROM market.trading_calendar WHERE exchange='SH' AND trade_date=?
        """, [day]).fetchone()
        observations = _observations(db, day, as_of) if opened == (True,) else []
        for clock in (OPENING_AUCTION, CONTINUOUS):
            deadline = datetime.combine(day, clock, SHANGHAI)
            visible = [quote for quote in observations if quote["batch_marker"] < deadline]
            bands = {
                tuple(Decimal(quote[key]) for key in ("pre_close", "limit_up", "limit_down"))
                for quote in visible
            }
            if opened != (True,):
                state = "交易日历未证实"
            elif len(bands) > 1:
                state = "截止前价带冲突"
            elif visible:
                state = "账面时点符合"
            elif as_of < deadline:
                state = "截止时间未到"
            else:
                state = "缺截止前同日收据"
            quote = visible[0] if len(bands) == 1 else None
            report.append({
                "date": day, "deadline": deadline, "receipt_status": state, "quote": quote,
                "limit_within_band": (
                    Decimal(quote["limit_down"]) <= LIMIT <= Decimal(quote["limit_up"])
                    if quote else None
                ),
                "trade_status_verified": False,
                "approved_shares": 0, "orders": 0, "fills": 0, "cash": INITIAL_CASH,
            })
    return report


def markdown(report: list[dict], *, read_completed_at: datetime) -> str:
    table = [
        "| 读取时间（北京时间） | 冻结证券 | 观察限价（元） | 情景手数（股） |",
        "| --- | --- | ---: | ---: |",
        f"| {read_completed_at.astimezone(SHANGHAI).isoformat(sep=' ')} |"
        f" {SYMBOL} | {LIMIT} | {QUANTITY} |",
        "",
        "| 日期 | 收据截止 | 价带证据 | 快照/批次 | 下限/上限 | 截止前实读 | 限价在价带内 |"
        " 交易状态 |"
        " 委托/成交 | 持仓 | 现金（元） |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: |",
    ]
    for row in report:
        quote = row["quote"]
        receipt = f"{quote['snapshot_id']}/{quote['capture_batch_id']}" if quote else "—"
        band = f"{quote['limit_down']}/{quote['limit_up']}" if quote else "—"
        contemporaneous = "是" if quote and read_completed_at < row["deadline"] else "—"
        inside = {True: "是", False: "否", None: "—"}[row["limit_within_band"]]
        table.append(
            f"| {row['date']} | {row['deadline']:%H:%M} | {row['receipt_status']} |"
            f" {receipt} | {band} | {contemporaneous} | {inside} |"
            f" 未获独立核证 | 0/0 | 空仓 | {row['cash']:.2f} |"
        )
    return "\n".join(table)


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        as_of = datetime.now(SHANGHAI)
        result = audit(db, as_of)
        read_completed_at = datetime.now(SHANGHAI)
        print(markdown(result, read_completed_at=read_completed_at))


if __name__ == "__main__":
    main()
