"""Audit same-close vendor valuation availability for a frozen twenty-stock price cohort."""

from __future__ import annotations

import argparse
import json
import re
from base64 import b64decode
from datetime import datetime, time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from hashlib import sha256

import duckdb

from app.config.settings import settings
from scripts.ingest.collect_tencent_stock_bands import DATASET, SOURCE, parse_bands
from scripts.research.audit_stock_condition_valuation import (
    EXECUTION_DAY,
    ORIGINAL_FREEZE,
    QUOTE_SNAPSHOT,
    SIGNAL_DAY,
    _receipt,
)
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH
from scripts.research.challenge_conditional_portfolio_drawdown import CENT
from scripts.research.compare_stock_condition_eligibility import ELIGIBLE, price_scenario
from scripts.research.freeze_stock_condition_candidates import (
    SHANGHAI,
    _rank_signals,
    _sessions,
    _signal_pool,
)

COHORT_SEALED = datetime.fromisoformat("2026-11-28T13:09:08.763691+08:00")
COHORT_DIGEST = "ca4078468ec144eec4d31f1c9a8abd681f2287fc199ecdad8a1d01f3fdb85ebf"
SAMPLE_RECEIPTS = (QUOTE_SNAPSHOT, 11676, 11677)


def _quote_rows(content: bytes, symbols: list[str], observed: datetime) -> dict[str, tuple]:
    codes = {symbol[-2:].lower() + symbol[:6]: symbol for symbol in symbols}
    parsed = parse_bands(content, observed_at=observed, trade_date=SIGNAL_DAY, codes=codes)
    rows = {}
    for code, line in re.findall(r'v_(\w+)="([^"]*)";', content.decode("gb18030")):
        if code not in codes:
            continue
        symbol = codes[code]
        meta = parsed[symbol]
        if (meta["status"] != "same_session"
                or datetime.fromisoformat(meta["quote_at"]).time() < time(15, 30)):
            continue
        fields = line.split("~")
        try:
            close, volume, pe, pb = (Decimal(fields[i]) for i in (3, 6, 39, 46))
        except InvalidOperation:
            continue
        if all(value.is_finite() for value in (close, volume, pe, pb)) and min(close, volume) > 0:
            rows[symbol] = (close, pe, pb)
    return rows


def audit(db: duckdb.DuckDBPyConnection, cutoff: datetime) -> dict:
    if cutoff.utcoffset() is None or not COHORT_SEALED < cutoff < datetime.combine(
        EXECUTION_DAY, time(9, 15), SHANGHAI,
    ):
        raise ValueError("audit time must lie between the cohort seal and target auction")
    signals, evidence, *_ = _signal_pool(db, _sessions(db, EXECUTION_DAY, ORIGINAL_FREEZE),
                                       ORIGINAL_FREEZE)
    ranked, _, _ = _rank_signals(signals)
    cohort = ranked[:20]
    inputs = [(i, row.symbol, str(row.close), str(row.technical_limit))
              for i, row in enumerate(cohort, 1)]
    digest = sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()
    if digest != COHORT_DIGEST:
        raise ValueError("the reconstructed twenty-stock cohort changed")

    same_close = dict(db.execute("""
        SELECT symbol, close FROM market.daily_bar
        WHERE symbol IN (SELECT unnest(?)) AND trade_date=? AND adjust_type='none'
          AND security_type='stock' AND quality_status='trusted' AND is_suspect IS FALSE
          AND source_count>=2 AND created_at<? AND updated_at<?
    """, [[row.symbol for row in cohort], SIGNAL_DAY, ORIGINAL_FREEZE,
          ORIGINAL_FREEZE]).fetchall())
    quotes = {}
    receipts = []
    for receipt_id, segment in zip(SAMPLE_RECEIPTS, (cohort[:4], cohort[4:12], cohort[12:]),
                                   strict=True):
        receipt = _receipt(db, receipt_id, dataset=DATASET, source=SOURCE, as_of=cutoff)
        if receipt is None:
            continue
        payload, observed, ready = receipt
        symbols = payload["symbols"]
        if set(symbols) != {row.symbol for row in segment}:
            raise ValueError(f"receipt {receipt_id} covers a different cohort")
        if receipt_id != QUOTE_SNAPSHOT and observed <= COHORT_SEALED:
            raise ValueError(f"receipt {receipt_id} predates cohort selection")
        content = b64decode(payload["response_base64"], validate=True)
        if sha256(content).hexdigest() != payload["body_sha256"]:
            raise ValueError(f"receipt {receipt_id} response hash mismatch")
        receipts.append((receipt_id, observed.astimezone(SHANGHAI), ready.astimezone(SHANGHAI)))
        quotes.update((symbol, (*values, receipt_id))
                      for symbol, values in _quote_rows(content, symbols, observed).items())

    rows = []
    for rank, row in enumerate(cohort, 1):
        match = quotes.get(row.symbol)
        candidate = {"rank": rank, "symbol": row.symbol, "close": row.close,
                     "technical_limit": row.technical_limit, "approved_shares": 0,
                     "reason": "缺同日有效供应商报价"}
        if match:
            close, pe, pb, receipt_id = match
            candidate.update(receipt_id=receipt_id, vendor_close=close, pe=pe, pb=pb)
            if close != row.close or same_close.get(row.symbol) != close:
                candidate["reason"] = "与双源可信收盘不匹配"
            elif min(pe, pb) <= 0:
                candidate["reason"] = "供应商估值非正值"
            else:
                cap = min(close * 15 / pe, close * Decimal("1.5") / pb).quantize(CENT, ROUND_DOWN)
                candidate.update(price_scenario(row, cap, EXECUTION_DAY))
        rows.append(candidate)
    accepted = {row["symbol"] for row in rows if row["reason"] == ELIGIBLE}
    reranked, _, _ = _rank_signals([row for row in cohort if row.symbol in accepted])
    return {"rows": rows, "receipts": receipts, "cutoff": cutoff,
            "rank_if_screened": [row.symbol for row in reranked],
            "chronological_windows": sum(all(r[6] <= r[5] for r in evidence[row.symbol])
                                         for row in cohort),
            "cash": INITIAL_CASH, "orders": [], "fills": [], "holdings": [],
            "execution_eligible": False}


def _table(result: dict) -> str:
    rows = result["rows"]
    lines = [
        "| 原排名 | 标的 | 可信收盘 | 技术价 | 腾讯 PE / PB | 估值上限 | 情景限价 |"
        " 三日下界 | 最早可达日 | 首单压力股数 | 批准股数 | 收据 | 结果 |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: |"
        " ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in rows:
        fields = ("rank", "symbol", "close", "technical_limit", "pe", "pb", "valuation_cap",
                  "scenario_limit", "day_three_floor", "earliest_touch", "stress_shares",
                  "approved_shares", "receipt_id", "reason")
        values = [str(row[key]) if row.get(key) is not None else "—" for key in fields]
        values[4:6] = [" / ".join(values[4:6])]
        lines.append("| " + " | ".join(values) + " |")
    lines.extend([
        "", "| 通过情景筛选后重排名次 | 量价血缘有序窗口 | 模拟活动委托 | 成交 | 持仓 | 现金 |",
        "| --- | ---: | ---: | ---: | --- | ---: |",
        f"| {'、'.join(result['rank_if_screened']) or '空'} | {result['chronological_windows']}"
        f" | 0 | 0 | 空仓 | {result['cash']:,.2f} 元 |",
        "", "| 原始收据 | 实收（北京时间） | 可审查时点（北京时间） |",
        "| ---: | --- | --- |",
    ])
    lines.extend(f"| {receipt} | {observed.isoformat()} | {ready.isoformat()} |"
                 for receipt, observed, ready in result["receipts"])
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
    print(_table(result))


if __name__ == "__main__":
    main()
