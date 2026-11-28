"""Compare filing-based and vendor valuation for the frozen November stock candidates."""

from __future__ import annotations

import argparse
import json
import re
from base64 import b64decode
from datetime import date, datetime, time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from hashlib import sha256

import duckdb

from app.config.settings import settings
from app.market.stock_board import StockBoard, stock_board
from scripts.ingest.collect_tencent_stock_bands import SHANGHAI, parse_bands
from scripts.research.challenge_conditional_fill_paths import INITIAL_CASH, VALID_OPENS
from scripts.research.challenge_conditional_portfolio_drawdown import CENT, price_step

D = Decimal
SIGNAL_DAY = date(2026, 11, 27)
EXECUTION_DAY = date(2026, 11, 30)
ORIGINAL_FREEZE = datetime(2026, 11, 28, 10, 58, 54, 749167, SHANGHAI)
QUOTE_SNAPSHOT = 11660
FILING_IDS = {
    "000883.SZ": (11661, 11662, 11663),
    "002032.SZ": (11668, 11669, 11670),
    "603898.SH": (11671, 11672, 11673),
    "600015.SH": (11664, 11665, 11666),
}
TECHNICAL_LIMITS = {
    "000883.SZ": D("4.49"), "002032.SZ": D("48.20"),
    "603898.SH": D("14.59"), "600015.SH": D("6.75"),
}


def _receipt(
    db: duckdb.DuckDBPyConnection, receipt_id: int, *, dataset: str, source: str,
    as_of: datetime,
) -> tuple[dict, datetime, datetime] | None:
    row = db.execute("""
        SELECT v.raw_payload, v.row_hash, b.request_params->>'observed_at_utc', b.finished_at
        FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
        WHERE v.id=? AND v.dataset=? AND b.dataset=v.dataset AND v.source_name=?
          AND b.source_name=v.source_name AND b.status='success' AND b.finished_at<?
    """, [receipt_id, dataset, source, as_of]).fetchone()
    if not row or not row[2]:
        return None
    observed_at = datetime.fromisoformat(row[2])
    if observed_at.utcoffset() is None or observed_at >= as_of:
        return None
    payload = json.loads(row[0])
    # Both collectors hash the unmodified JSON payload, with distinct Unicode settings.
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=(source == "tencent")).encode()
    if sha256(canonical).hexdigest() != row[1]:
        raise ValueError(f"receipt {receipt_id} payload changed")
    return payload, observed_at, max(row[3], observed_at)


def _file_metrics(doc: dict, *, bank: bool) -> tuple[Decimal, Decimal]:
    values = doc["manual_transcription"]
    unit = "CNY_million" if bank else "CNY"
    if values["unit"] != unit:
        raise ValueError("unsupported filing unit")
    multiplier = D(1_000_000 if bank else 1)
    if "reported_common_net" in values:
        return (D(values["reported_common_net"]) * multiplier,
                D(values["reported_common_recurring_net"]) * multiplier)
    distribution = D(values["perpetual_interest"]) if bank else D(0)
    return ((D(values["reported_parent_net"]) - distribution) * multiplier,
            (D(values["reported_parent_recurring_net"]) - distribution) * multiplier)


def _valuation(close: Decimal, ttm: Decimal, book: Decimal, shares: Decimal) -> dict:
    if not all(value.is_finite() for value in (close, ttm, book, shares)):
        raise ValueError("filing valuation requires finite amounts")
    if min(book, shares, close) <= 0:
        raise ValueError("need positive common equity, shares and close")
    eps, bvps = ttm / shares, book / shares
    return {"ttm_common_profit": ttm, "eps": eps, "book_per_share": bvps,
            "pe_ttm": close / eps if eps > 0 else None, "pb": close / bvps,
            "pe_15_cap": (eps * 15).quantize(CENT, ROUND_DOWN) if eps > 0 else None,
            "pb_1_5_cap": (bvps * D("1.5")).quantize(CENT, ROUND_DOWN)}


def _filings(db: duckdb.DuckDBPyConnection, symbol: str, close: Decimal, as_of: datetime) -> dict:
    ids = FILING_IDS.get(symbol, ())
    if not ids:
        return {}
    docs = []
    available_at = []
    periods = ("2025-09-30", "2025-12-31", "2026-09-30")
    for receipt, period in zip(ids, periods, strict=True):
        found = _receipt(db, receipt, dataset="stock_condition_valuation_filing_audit",
                         source="issuer_disclosure", as_of=as_of)
        if found is None:
            return {}
        doc, _, ready = found
        published = date.fromisoformat(doc["public_disclosure_date"])
        if (
            doc["symbol"] != symbol or doc["period_or_event"] != period
            or not date.fromisoformat(period) < published <= SIGNAL_DAY
        ):
            raise ValueError(f"unexpected issuer filing {receipt}")
        docs.append(doc)
        available_at.append(ready)
    bank = symbol == "600015.SH"
    prior, year, current = (_file_metrics(doc, bank=bank) for doc in docs)
    balance = docs[-1]["manual_transcription"]
    if bank:
        equity = D(balance["common_equity"]) * 1_000_000
        shares = D(docs[1]["manual_transcription"]["ordinary_share_count"])
    else:
        equity, shares = D(balance["parent_equity"]), D(balance["issuer_share_capital"])
    return {
        **_valuation(close, year[0] + current[0] - prior[0], equity, shares),
        "recurring": _valuation(close, year[1] + current[1] - prior[1], equity, shares),
        "source_snapshot_ids": ids,
        "available_at": max(available_at),
    }


def earliest_band_touch(
    symbol: str, prior_close: Decimal, limit: Decimal, *, through: int = 20,
) -> tuple[int | None, list[Decimal]]:
    """Lower price bound with the ordinary band and a fixed prior-close basis."""
    if stock_board(symbol) not in {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}:
        raise ValueError("the ordinary ten-percent scenario requires a main-board stock")
    if not 1 <= through <= 20 or any(
        not price.is_finite() or price < CENT or price % CENT for price in (prior_close, limit)
    ):
        raise ValueError("whole-cent prices and a one-to-twenty-session horizon are required")
    floor = prior_close
    floors, first = [], None
    for day in range(1, through + 1):
        floor = price_step(symbol, floor, rising=False)
        floors.append(floor)
        if first is None and floor <= limit:
            first = day
    return first, floors


def audit(db: duckdb.DuckDBPyConnection, as_of: datetime) -> dict:
    if as_of.utcoffset() is None:
        raise ValueError("as-of time requires an offset")
    if as_of >= datetime.combine(EXECUTION_DAY, time(9, 15), SHANGHAI):
        raise ValueError("the original target has passed its pre-auction cutoff")
    receipt = _receipt(db, QUOTE_SNAPSHOT, dataset="stock_price_band_observation",
                       source="tencent", as_of=as_of)
    quotes = {}
    if receipt:
        payload, observed, ready = receipt
        content = b64decode(payload["response_base64"], validate=True)
        if sha256(content).hexdigest() != payload["body_sha256"]:
            raise ValueError("vendor response hash mismatch")
        codes = {symbol[-2:].lower() + symbol[:6]: symbol for symbol in TECHNICAL_LIMITS}
        parsed = parse_bands(content, observed_at=observed, trade_date=SIGNAL_DAY, codes=codes)
        for code, line in re.findall(r'v_(\w+)="([^"]*)";', content.decode("gb18030")):
            if code in codes and parsed[codes[code]]["status"] == "same_session":
                quotes[codes[code]] = line.split("~")
    candidates = []
    for symbol, technical in TECHNICAL_LIMITS.items():
        row = db.execute("""
            SELECT close FROM market.daily_bar
            WHERE symbol=? AND trade_date=? AND adjust_type='none'
              AND security_type='stock' AND quality_status='trusted' AND is_suspect IS FALSE
              AND source_count>=2 AND created_at<? AND updated_at<?
        """, [symbol, SIGNAL_DAY, as_of, as_of]).fetchone()
        if row is None:
            raise ValueError(f"missing contemporaneous dual-source close: {symbol}")
        close = row[0]
        fields = quotes.get(symbol)
        vendor, visible_at = {}, None
        if fields is not None:
            try:
                quote_close, volume, pe, pb = (D(fields[index]) for index in (3, 6, 39, 46))
            except InvalidOperation:
                pass
            else:
                values = (quote_close, volume, pe, pb)
                if (
                    all(value.is_finite() for value in values)
                    and quote_close == close and volume > 0
                ):
                    vendor = {"pe_ttm": pe, "pb": pb, "snapshot_id": QUOTE_SNAPSHOT,
                              "valuation_cap": (min(close * 15 / pe, close * D("1.5") / pb)
                                                .quantize(CENT, ROUND_DOWN)
                                                if min(pe, pb) > 0 else None)}
                    visible_at = ready
        filing = _filings(db, symbol, close, as_of)
        limit, first, floors = None, None, []
        if not filing:
            decision = "filings_unavailable_at_cutoff"
        elif filing["pe_15_cap"] is None:
            decision = "nonpositive_common_ttm_earnings"
        else:
            limit = min(technical, filing["pe_15_cap"], filing["pb_1_5_cap"])
            if limit < CENT:
                decision = "limit_below_price_tick"
            else:
                first, floors = earliest_band_touch(symbol, close, limit)
                decision = (
                    "no_touch_within_lifetime_in_ordinary_band_scenario"
                    if floors[VALID_OPENS - 1] > limit else "preopen_execution_unverified"
                )
        candidates.append({
            "symbol": symbol, "close": close, "technical_limit": technical,
            "vendor_fields": vendor, "vendor_available_at": visible_at, "filing": filing,
            "audited_research_limit": limit, "ordinary_band_first_possible_touch": first,
            "ordinary_band_first_three_floors": floors[:VALID_OPENS],
            "blocked_in_three_sessions_under_ordinary_band": (
                floors[VALID_OPENS - 1] > limit if floors else None
            ),
            "decision": decision, "approved_shares": 0,
        })
    return {"audit_at": as_of, "original_freeze": ORIGINAL_FREEZE, "execution_eligible": False,
            "candidates": candidates, "cash": INITIAL_CASH, "orders": [], "holdings": []}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    cutoff = parser.parse_args().as_of or datetime.now(SHANGHAI)
    if cutoff.utcoffset() is None or cutoff > datetime.now(SHANGHAI):
        raise ValueError("require an as-of timestamp at or before the current time")
    with duckdb.connect(settings.metadata_db_path, read_only=True) as database:
        database.execute("SET TimeZone = 'UTC'")
        database.execute("BEGIN TRANSACTION")
        result = audit(database, cutoff)
    print(json.dumps(result, default=str, indent=2))
