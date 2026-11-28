"""Reprice selected frozen September quotes from issuer disclosures."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
from decimal import Decimal

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_condition_valuation import (
    _receipt,
    _valuation,
    earliest_band_touch,
)
from scripts.research.challenge_conditional_fill_paths import CASES, INITIAL_CASH, VALID_OPENS
from scripts.research.freeze_stock_condition_candidates import SHANGHAI

DATASET = "stock_condition_valuation_filing_audit"
SOURCE = "issuer_disclosure"
PERIODS = (date(2025, 6, 30), date(2025, 12, 31), date(2026, 6, 30))
OPENINGS = {date(2026, 9, 23): date(2026, 9, 24), date(2026, 9, 24): date(2026, 9, 28)}
RECEIPTS = {
    "601298.SH": (11697, 11698, 11699),
    "601998.SH": (11700, 11701, 11702, 11703),
    "600803.SH": (11704, 11705, 11706, 11707),
    "605008.SH": (11708, 11709, 11710),
    "600886.SH": (11711, 11712, 11713),
    "600377.SH": (11714, 11715, 11716),
    "601328.SH": (11717, 11718, 11719),
}


def issuer_reprice(symbol: str, close: Decimal, technical: Decimal, filings: list[dict]) -> dict:
    prior, annual, interim, *actions = filings
    if any(row["unit"] != "CNY" for row in filings):
        raise ValueError("issuer amounts must use CNY")
    prior_profit = Decimal(prior["ordinary_profit"])
    if Decimal(interim["prior_ordinary_profit"]) != prior_profit:
        raise ValueError("reported comparative ordinary profit changed")
    interim_profit = Decimal(interim["ordinary_profit"])
    if symbol == "601998.SH":
        distribution, = actions
        if Decimal(distribution["ordinary_profit"]) != interim_profit:
            raise ValueError("interim filing and distribution ordinary profit differ")
        shares = Decimal(distribution["issued_shares"])
    else:
        shares = Decimal(interim["issued_shares"])
    if symbol == "600803.SH":
        cancellation, = actions
        retired = Decimal(cancellation["retired_shares"])
        after = Decimal(cancellation["issued_shares"])
        if not 0 < retired < shares or after != shares - retired:
            raise ValueError("repurchase cancellation does not reconcile issued shares")
        shares = after
    if shares != shares.to_integral_value():
        raise ValueError("expected whole shares")
    ttm = Decimal(annual["ordinary_profit"]) + interim_profit - prior_profit
    value = _valuation(close, ttm, Decimal(interim["ordinary_equity"]), shares)
    pe_cap, pb_cap = value["pe_15_cap"], value["pb_1_5_cap"]
    limit = min(technical, pe_cap, pb_cap) if pe_cap is not None else Decimal(0)
    if limit <= 0:
        limit = None
    first, floors = (earliest_band_touch(symbol, close, limit, through=VALID_OPENS)
                     if limit is not None else (None, []))
    return {**value, "limit": limit, "day_three_floor": floors[-1] if floors else None,
            "first_day": first}


def _filings(
    db: duckdb.DuckDBPyConnection, symbol: str, signal: date, cutoff: datetime,
) -> tuple[list[dict], datetime | None]:
    payloads, timestamps = [], []
    periods = PERIODS
    if symbol == "601998.SH":
        periods = (*periods, date(2026, 6, 30))
    if symbol == "600803.SH":
        periods = (*periods, date(2026, 8, 7))
    for snapshot_id, period in zip(RECEIPTS[symbol], periods, strict=True):
        found = _receipt(db, snapshot_id, dataset=DATASET, source=SOURCE, as_of=cutoff)
        if found is None:
            return [], None
        payload, _, ready = found
        disclosed = date.fromisoformat(payload["public_disclosure_date"])
        if (payload["symbol"] != symbol or payload["period_or_event"] != str(period)
                or not period < disclosed < signal):
            raise ValueError(f"issuer disclosure {snapshot_id} has invalid identity or clock")
        payloads.append(payload["manual_transcription"])
        timestamps.append(ready)
    return payloads, max(timestamps)


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> str:
    if as_of.utcoffset() is None:
        raise ValueError("audit time requires an offset")
    lines = [
        "| 信号日 | 冻结排名 | 标的 | 收盘 | 技术价 | 旧诊断限价 | TTM 普通股利润 |"
        " PE 15 上限 | PB 1.5 上限 | 财报复算限价 | 第三日理论下界 |"
        " 三日内最早理论触价日 | 原截点本地财报 | 审计说明 |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        " ---: | --- | --- |",
    ]
    for signal, plans in CASES.items():
        decision_cutoff = datetime.combine(OPENINGS[signal], time(9, 15), SHANGHAI)
        market_cutoff = min(as_of, decision_cutoff)
        for rank, (symbol, technical, close, old) in enumerate(plans, 1):
            start = f"| {signal} | {rank} | {symbol} | {close} | {technical} | {old or '—'} |"
            if symbol not in RECEIPTS:
                lines.append(start + " — | — | — | — | — | — | — | 本轮未复算 |")
                continue
            rows = db.execute("""
                SELECT close FROM market.daily_bar WHERE symbol=? AND trade_date=?
                  AND security_type='stock' AND adjust_type='none' AND quality_status='trusted'
                  AND is_suspect IS FALSE AND created_at<? AND updated_at<?
            """, [symbol, signal, market_cutoff, market_cutoff]).fetchall()
            if rows != [(Decimal(close),)]:
                lines.append(start + " — | — | — | — | — | — | — | 截点缺匹配收盘 |")
                continue
            filings, ready = _filings(db, symbol, signal, as_of)
            if ready is None:
                lines.append(start + " — | — | — | — | — | — | 缺 | 审计截点缺完整收据 |")
                continue
            price = issuer_reprice(symbol, Decimal(close), Decimal(technical), filings)
            fields = ("ttm_common_profit", "pe_15_cap", "pb_1_5_cap", "limit", "day_three_floor",
                      "first_day")
            cells = (str(price[key]) if price[key] is not None else "—" for key in fields)
            values = " | ".join(cells)
            status = "收据早于截点" if ready < decision_cutoff else "缺"
            reason = "普通股 TTM 利润非正，排除" if price["pe_15_cap"] is None else "复算"
            lines.append(start + f" {values} | {status} | 事后核算，{reason} |")
    return "\n".join((*lines, "", "| 研究委托 | 成交 | 持仓 | 现金 |",
                      "| ---: | ---: | --- | ---: |", f"| 0 | 0 | 空仓 | {INITIAL_CASH:,.2f} |"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.as_of.utcoffset() is None or args.as_of > datetime.now(SHANGHAI):
        parser.error("--as-of requires a timezone offset and an elapsed cutoff")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        print(audit(db, args.as_of))


if __name__ == "__main__":
    main()
