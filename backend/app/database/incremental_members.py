"""Compact release membership for exact rows from immutable 4C control history.

Only identifiers and observation fields vary. Neither masks nor writable control
tables are consulted on read. A changed body remains a full new observation.
"""

import json

from app.database import (
    incremental_files,
    lake_binding as lake,
    market_history as history,
    parquet_registry as registry,
    raw_history,
)

COLUMN = "__frozen_body_id"
VALUATION = "research.valuation_history"
DONOR = "__valuation_owner"
SUPPORTED = {history.DAILY, history.ADJUSTMENT, history.STATEMENT,
             raw_history.DAILY, raw_history.FINANCE}


def basis(data, name):
    if name not in SUPPORTED:
        raise ValueError("unsupported release membership")
    info = history.receipt(data)
    queries = history.queries(data, info)
    return f"({queries[history.base(name)]})"


def receipt_columns(name):
    fields = ["id"]
    if name in history.RAW:
        fields.append("batch_id")
        if name == raw_history.DAILY:
            fields.append("imported_at")
    elif name == history.ADJUSTMENT:
        fields.extend(["release_id", "updated_at"])
    return fields


def _valuation_files(folder):
    paths = registry.registered(folder)
    if not paths:
        raise ValueError("missing registered valuation body")
    manifest = folder / "manifest.json"
    ref = json.loads(manifest.read_bytes()).get("frozen_members") if manifest.is_file() else None
    return f"read_parquet({lake.sql_path(paths)}, hive_partitioning=false)", ref


def valuation_owner_scan(folder):
    """Expose the direct body owner while comparing a new sweep with its parent."""
    scan, ref = _valuation_files(folder)
    tag = lake.sql_path(folder.parents[1].name)
    if not ref:
        return f"(SELECT *, {tag} AS {DONOR} FROM {scan})"
    return _valuation(folder.parents[4], scan, ref, origin=tag)


def _valuation(data, scan, receipt, *, origin=None):
    if (receipt.get("base") != registry.READY or receipt.get("name") != VALUATION
            or receipt.get("version") != 1 or not receipt["donors"] or receipt["rows"] <= 0):
        raise ValueError("invalid valuation references")
    owners = []
    for tag in receipt["donors"]:
        folder = data / "warm/exported" / incremental_files.tag_name(tag)
        body, ref = _valuation_files(folder / "research/valuation_history")
        if ref:
            # Follow only a single hop, even after years of repeated observations.
            body = f"(SELECT * EXCLUDE ({DONOR}) FROM {body} WHERE {DONOR} IS NULL)"
        owners.append(f"SELECT *, {lake.sql_path(tag)} AS {DONOR} FROM {body}")
    full = f", {origin} AS {DONOR}" if origin else ""
    linked = f", r.{DONOR} AS {DONOR}" if origin else ""
    return f"""(
        SELECT * EXCLUDE ({DONOR}) {full} FROM {scan} WHERE {DONOR} IS NULL
        UNION ALL BY NAME
        SELECT b.* EXCLUDE ({DONOR}) REPLACE (r.observed_at AS observed_at) {linked}
        FROM {scan} r LEFT JOIN ({" UNION ALL BY NAME ".join(owners)}) b
            USING(symbol, trade_date, {DONOR})
        WHERE r.{DONOR} IS NOT NULL AND
            CASE WHEN b.symbol IS NULL THEN error('missing valuation body') ELSE true END
    )"""


def restore(data, name, scan, receipt):
    if name == VALUATION:
        return _valuation(data, scan, receipt)
    if (receipt.get("base") != history.READY or receipt.get("name") != name
            or receipt.get("version") != 1 or receipt.get("rows", 0) <= 0):
        raise ValueError("unrecognized frozen release projection")
    owner = basis(data, name)
    fields = ", ".join(f"r.{col} AS {col}" for col in receipt_columns(name))
    return f"""(
        SELECT * EXCLUDE ({COLUMN}) FROM {scan} WHERE {COLUMN} IS NULL
        UNION ALL BY NAME
        SELECT b.* REPLACE ({fields}) FROM {scan} r LEFT JOIN {owner} b
            ON r.{COLUMN}=b.id
        WHERE r.{COLUMN} IS NOT NULL AND
              CASE WHEN b.id IS NULL THEN error('missing release body') ELSE true END
    )"""
