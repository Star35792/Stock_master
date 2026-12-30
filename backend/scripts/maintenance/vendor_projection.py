"""Build the small receipt tables for the fixed raw daily snapshot in the open vault."""

from pathlib import Path

from app.database.vendor_projection import (
    BASE_BATCH,
    LINK_START,
    TABLES,
    TAG,
    TRADE_DATE,
    dump_scan,
)


def build(c) -> list[str]:
    """The caller owns the vault transaction and checks every reconstructed column."""
    data = Path("data").resolve()
    folder = data / "warm" / "exported" / TAG / "raw" / "daily_bar"
    path = folder.as_posix().replace("'", "''")
    raw = f"read_parquet('{path}/**/*.parquet', hive_partitioning=false)"
    # The time and the non-price attributes are batch facts. Do not derive them
    # from a current security master, a timezone setting, or the file mtime.
    c.execute(f"""
        CREATE TABLE vault.main.vendor_batches AS
        SELECT DISTINCT batch_id, source_name, source_type, source_priority, security_type,
               adjust_type, pre_close, change_amount, pct_change, turnover_rate, amplitude,
               imported_at, limit_up, limit_down, is_suspended, special_treatment_status
        FROM {raw} WHERE source_name='hithink_finance_dump'
    """)
    if c.execute("""
        SELECT 1 FROM vault.main.vendor_batches GROUP BY batch_id HAVING count(*) <> 1
    """).fetchone():
        raise ValueError("ambiguous daily dump batch constants")
    # A row in an earlier incremental download can have a different payload for
    # the same business key. Only reuse a byte-identical payload with its own hash.
    c.execute(f"""
        CREATE TABLE vault.main.vendor_links AS
        SELECT r.id, r.batch_id, r.symbol, r.trade_date
        FROM {raw} r
        JOIN {dump_scan(data)} z ON r.symbol=z.thscode AND r.trade_date={TRADE_DATE}
        WHERE r.source_name='hithink_finance_dump' AND r.trade_date >= DATE '{LINK_START}'
          AND {TRADE_DATE} >= DATE '{LINK_START}'
          AND r.raw_payload::VARCHAR=to_json(z)::VARCHAR
          AND r.row_hash=sha256(to_json(z)::VARCHAR)
    """)
    # Legacy rows with no JSON, different values, and all other sources retain
    # their original representation. The full import alone has NULL surrogate IDs.
    c.execute(f"""
        CREATE TABLE vault.main.vendor_other AS
        SELECT r.* FROM {raw} r
        ANTI JOIN vault.main.vendor_links l ON r.id=l.id AND r.batch_id=l.batch_id
        WHERE r.batch_id IS DISTINCT FROM {BASE_BATCH}
    """)
    return list(TABLES)
