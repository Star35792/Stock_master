"""Immutable raw memberships registered in DuckLake without rewriting the vendor rows."""

from pathlib import Path

from app.database import sealed_lake as seal

DAILY = "raw.daily_bar"
FINANCE = "raw.financial_payload"
SOURCES = {
    "bars": "20261111-0250-data-close/raw/daily_bar",
    "finance": "20261111-0250-data-close/raw/financial_payload",
    "later": "20261121-094122-price-volume-catchup/raw/daily_bar",
    "index_bars": "20261118-094248-csi300-history/raw/daily_bar",
}


def sources(data: Path, info):
    if info["layers"].keys() != SOURCES.keys():
        raise ValueError("unexpected raw observation set")
    scans = {}
    for name, layer in SOURCES.items():
        item = info["layers"][name]
        folder = data / "warm/exported" / layer
        seal.verify_layer(folder, item, archived=False)
        scans[name] = seal.parquet(folder, item["files"])
    return scans


def membership(scans):
    # These bounds describe the verified control window only. In particular,
    # unnumbered raw observations belong to the old release, never to this view.
    return {
        DAILY: f"""(
            SELECT * FROM {scans['bars']} WHERE id IS NOT NULL AND trade_date>=DATE '2026-08-14'
            UNION ALL SELECT * FROM {scans['later']}
            UNION ALL SELECT * FROM {scans['index_bars']} WHERE id>11281835
        )""",
        FINANCE: f"(SELECT * FROM {scans['finance']} WHERE report_date>=DATE '2026-08-14')",
    }


RECEIPTS = "control_history.raw_receipts"
WRITERS = "control_history.raw_writers"


def visible(name, physical):
    """An observation keeps its batch, timestamp and ID even when reusing a prior row."""
    # Keep each REPLACE/EXCLUDE list to one field. DuckDB serializes longer
    # lists through an unordered map, changing the stored SQL on checkpoint.
    projection = f"""SELECT b.* REPLACE (r.id AS id), r.batch_id AS new_batch
        {", r.imported_at AS new_clock" if name == DAILY else ""}
        FROM {RECEIPTS} r LEFT JOIN ({physical}) b ON r.owner_id=b.id
        WHERE r.relation_name='{name}' AND
            CASE WHEN b.id IS NULL THEN error('missing raw body') ELSE true END"""
    projection = f"""SELECT * EXCLUDE (new_batch) REPLACE (new_batch AS batch_id)
        FROM ({projection})"""
    if name == DAILY:
        projection = f"""SELECT * EXCLUDE (new_clock) REPLACE (new_clock AS imported_at)
            FROM ({projection})"""
    return f"SELECT * FROM ({physical}) UNION ALL {projection}"


def repeated(name, columns, candidates, source):
    """Use the supplier hash only to find candidates. Compare every non-receipt field."""
    if name not in (DAILY, FINANCE) or not all(col.isidentifier() for col in columns):
        raise ValueError("unsupported raw relation")
    omit = {"id", "batch_id", "row_hash", "raw_payload"}
    clock = "NULL::TIMESTAMPTZ"
    if name == DAILY:
        omit.add("imported_at")
        clock = "a.imported_at"
    fields = " AND ".join(
        f'a."{k}" IS NOT DISTINCT FROM b."{k}"' for k in columns if k not in omit
    )
    # The oldest exact body cannot itself need a reference to a newer row.
    return f"""
        INSERT INTO {RECEIPTS}
        SELECT '{name}', a.id, min(b.id), a.batch_id, {clock}
        FROM ({candidates}) a JOIN ({source}) b
          ON a.row_hash IS NOT DISTINCT FROM b.row_hash AND b.id<a.id
        WHERE a.batch_id IS NOT NULL AND {fields}
          AND encode(a.raw_payload::VARCHAR) IS NOT DISTINCT FROM encode(b.raw_payload::VARCHAR)
        GROUP BY ALL
    """
