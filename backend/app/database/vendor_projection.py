"""Lossless raw projection for the sealed October 2026 daily snapshot."""

from pathlib import Path

TABLES = ("vendor_batches", "vendor_links", "vendor_other")
TAG = "20261027-data-close-v2"
BASE_BATCH = 5818
# Earlier sessions have exactly one raw row per vendor row, from the full import.
# From this date on we must retain explicit inclusion, batch and surrogate ID.
LINK_START = "2026-07-23"
TRADE_DATE = "epoch_ms(z.date_ms + 28800000)::DATE"


def dump_scan(data: Path) -> str:
    path = (data / "hithink_dumps/daily-k.parquet").as_posix().replace("'", "''")
    return f"read_parquet('{path}', hive_partitioning=false)"


def projection(data: Path, scans: dict[str, str]) -> str:
    """Recreate raw rows from the pinned input and the verified receipt relations."""
    batches, links, other = (scans[t] for t in TABLES)
    return f"""(
        SELECT l.id, b.batch_id, b.source_name, b.source_type, b.source_priority,
               z.thscode AS symbol, z.thscode AS raw_symbol, b.security_type,
               {TRADE_DATE} AS trade_date, b.adjust_type,
               z.open_price::DECIMAL(18,4) AS open, z.high_price::DECIMAL(18,4) AS high,
               z.low_price::DECIMAL(18,4) AS low, z.close_price::DECIMAL(18,4) AS close,
               b.pre_close, b.change_amount, b.pct_change,
               z.volume::DECIMAL(24,4) AS volume, z.turnover::DECIMAL(24,4) AS amount,
               b.turnover_rate, b.amplitude,
               to_json(z) AS raw_payload, sha256(to_json(z)::VARCHAR) AS row_hash,
               b.imported_at, b.limit_up, b.limit_down, b.is_suspended,
               b.special_treatment_status
        FROM {dump_scan(data)} z
        LEFT JOIN {links} l ON z.thscode=l.symbol AND {TRADE_DATE}=l.trade_date
        JOIN {batches} b ON b.batch_id=coalesce(l.batch_id, {BASE_BATCH})
        WHERE {TRADE_DATE} < DATE '{LINK_START}' OR l.batch_id IS NOT NULL
        UNION ALL SELECT * FROM {other}
    )"""
