"""Attribute missing daily signal inputs in the frozen November lookback comparison."""

import argparse
import json
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_signal_lookback import (
    EXECUTION_DAY,
    ORIGINAL_FREEZE,
    SHORT_SESSIONS,
    _ordered_lineage,
    _price_history,
)
from scripts.research.freeze_stock_condition_candidates import (
    BOARD,
    SHANGHAI,
    _sessions,
    stock_board,
)

_RAW_ROWS = """
SELECT r.id, r.symbol, r.source_name, r.imported_at,
       b.status IN ('success', 'partial')
           AND b.started_at <= r.imported_at AND r.imported_at <= b.finished_at
           AND b.finished_at < $cutoff AS batch_completed_before_cutoff
FROM raw.daily_bar r LEFT JOIN raw.import_batch b
  ON b.id=r.batch_id AND b.source_name=r.source_name
WHERE r.trade_date=$signal AND r.security_type='stock' AND r.adjust_type='none'
  AND r.is_suspended IS FALSE AND r.open>0 AND r.high>0 AND r.low>0 AND r.close>0
  AND r.volume>0 AND r.amount>0
  AND r.imported_at >= $close_boundary AND r.imported_at < $observation
"""


def _daily_timing(
    db: duckdb.DuckDBPyConnection, signal: date, execution: date, observation: datetime,
) -> dict:
    cutoff = min(datetime.combine(execution, time(9, 15), SHANGHAI), observation)
    raw_symbols = set()
    completed_raw_ids = set()
    completed_symbols = set()
    completed_by_source = defaultdict(set)
    first_raw = None
    for raw_id, symbol, source, imported_at, batch_completed in db.execute(_RAW_ROWS, {
        "signal": signal, "close_boundary": datetime.combine(signal, time(15, 30), SHANGHAI),
        "observation": observation, "cutoff": cutoff,
    }).fetchall():
        if stock_board(symbol) not in BOARD:
            continue
        if first_raw is None or imported_at < first_raw:
            first_raw = imported_at
        if imported_at >= cutoff:
            continue
        raw_symbols.add(symbol)
        if batch_completed:
            completed_raw_ids.add(raw_id)
            completed_symbols.add(symbol)
            completed_by_source[source].add(symbol)

    matched, ordered, ready, late_market = set(), set(), set(), set()
    for symbol, rows in _price_history(db, (signal,), observation).items():
        for row in rows:
            _, _, _, _, raw_id, updated_at, imported_at, *_, created_at, _, _ = row
            if max(created_at, updated_at, imported_at) < cutoff:
                matched.add(symbol)
                if _ordered_lineage(row):
                    ordered.add(symbol)
                    if raw_id in completed_raw_ids:
                        ready.add(symbol)
            elif raw_id in completed_raw_ids and _ordered_lineage(row):
                late_market.add(symbol)
    return {
        "signal_date": signal,
        "execution_date": execution,
        "input_cutoff": cutoff,
        "first_retained_post_close_raw": first_raw.astimezone(SHANGHAI) if first_raw else None,
        "raw_recorded": len(raw_symbols),
        "raw_batch_completed": len(completed_symbols),
        "batch_completed_by_source": {
            source: len(symbols) for source, symbols in sorted(completed_by_source.items())
        },
        "market_selected_price_matched": len(matched),
        "market_selected_lineage_ordered": len(ordered),
        "market_selected_ordered_and_batch_completed": len(ready),
        "raw_batch_completed_without_matching_ordered_market": len(completed_symbols - ready),
        "raw_batch_completed_with_late_selected_market": len(late_market - ready),
    }


def audit(db: duckdb.DuckDBPyConnection) -> list[dict]:
    sessions = _sessions(db, EXECUTION_DAY, ORIGINAL_FREEZE)[-SHORT_SESSIONS:]
    return [
        _daily_timing(db, signal, execution, ORIGINAL_FREEZE)
        for signal, execution in zip(sessions, (*sessions[1:], EXECUTION_DAY), strict=True)
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=settings.metadata_db_path)
    args = parser.parse_args(argv)
    options = {"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}
    with duckdb.connect(args.database, read_only=True, config=options) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        result = audit(db)
    print(json.dumps(result, indent=2, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
