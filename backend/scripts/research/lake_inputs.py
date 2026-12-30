"""Pinned dependencies for the offline research snapshot. No ORM or application startup."""

import hashlib
import json
import shutil
from pathlib import Path

import duckdb

from app.database import lake_binding as lake, shared_lake
from app.repositories.warm_layer import WARM_TABLE_KEYS, WarmLayerStore, checkpoint_hash
from scripts.maintenance.checkpoint_warm_layer import _layer

ROOT = Path("data/research_lake/20261226-v1")
TAG = "20261226-1755-delisted-daily-backfill"
QFQ = "f00314acaa06d11122d760b01dc72165f23da02a64988f03e87e6d812b6c33e5"
CONTROL = Path("data/stock_master.duckdb")
HISTORY = Path("data/research.duckdb")
WARM = {
    ".".join(k): ",".join(v)
    for k, v in WARM_TABLE_KEYS.items()
    if k[0] in {"market", "fundamental", "factor"}
}
# The replay sees the pinned facts only. Additional current-control keys live separately.
KEYS = {
    "market.security": "symbol",
    "market.trading_calendar": "exchange,trade_date",
    "market.security_industry_history": "symbol,effective_from",
    "market.corporate_action": "symbol,ex_date,action_type,source_name",
    "strategy.backtest_run": "id",
    "market.daily_bar": WARM["market.daily_bar"],
    "market.security_status_event": "symbol,trade_date,status,source_name",
    "market.adjustment_factor": WARM["market.adjustment_factor"],
    "market.prices_qfq": "symbol,trade_date",
    "fundamental.financial_statement": WARM["fundamental.financial_statement"],
    "fundamental.financial_statement_revision": WARM["fundamental.financial_statement"]
    + ",revision_no",
    "fundamental.financial_indicator": "symbol,report,ability,indicator_name",
    "market.index_constituent_snapshot": "snapshot_date,index_symbol,member_symbol",
    "market.valuation_snapshot": "symbol,trade_date,source_name",
    "factor.factor_definition": "name,version",
    "factor.factor_run": "id",
    "factor.factor_value": WARM["factor.factor_value"],
}
DATES = {
    "market.security": "list_date",
    "market.security_industry_history": "effective_from",
    "market.corporate_action": "ex_date",
    "market.index_constituent_snapshot": "snapshot_date",
    "fundamental.financial_statement": "report_date",
    "fundamental.financial_statement_revision": "report_date",
    "fundamental.financial_indicator": "report",
    "factor.factor_run": "input_end_date",
    "factor.factor_definition": "created_at",
    "strategy.backtest_run": None,
}
TRUST = {
    "market.daily_bar": "quality_status='trusted' AND is_suspect IS FALSE AND adjust_type='none'",
    "market.adjustment_factor": "quality_status='trusted'",
}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def tree(folder):
    return {
        p.relative_to(folder).as_posix(): [p.stat().st_size, sha(p)]
        for p in sorted(folder.rglob("*.parquet"))
    }


def guards():
    if not Path("app/repositories/warm_layer.py").is_file():
        raise ValueError("run from backend/")
    if shutil.disk_usage("data").free < 32 * 2**30:
        raise RuntimeError("insufficient reserve")
    for db, lock in [(CONTROL, "duckdb_write"), (HISTORY, "research_write")]:
        marker = Path(f"data/{lock}.lock")
        if (
            not db.is_file()
            or Path(f"{db}.wal").exists()
            or (marker.exists() and marker.read_text().splitlines()[0] != "0")
        ):
            raise RuntimeError(f"source changed or writer present: {db}")


def source():
    guards()
    return _open_source()


def _open_source():
    store = WarmLayerStore()
    if store.latest_release_tag != TAG:
        raise ValueError("new warm head, freeze separately")
    c = store.connect(release_tag=TAG, attach_control=False)
    try:
        c.execute(
            "SET threads=2; SET memory_limit='3500MB'; SET max_temp_directory_size='12GB';"
            " SET preserve_insertion_order=false; SET TimeZone='UTC';"
            " ATTACH 'data/stock_master.duckdb' AS ctrl (READ_ONLY);"
            " ATTACH 'data/research.duckdb' AS hist (READ_ONLY)"
        )
    except BaseException:
        c.close()
        raise
    return c


def inventory(c):
    guards()
    return _inventory(c)


def _inventory(c):
    store = WarmLayerStore()
    if store.latest_release_tag != TAG:
        raise ValueError("head moved")
    lineage = store.release_lineage(TAG)
    summaries = {
        tag: store.release_path(tag) / "export_summary.json"
        for tag in store.release_sources(TAG)
    }
    meta = {tag: json.loads(p.read_bytes()) for tag, p in summaries.items()}
    checkpoint = meta[lineage[-1]]["checkpoint"]["tables"]
    layers = {}
    for name in WARM:
        layers[name] = []
        for path in store.table_globs(*name.split("."), release_tag=TAG):
            tag = path.parents[1].name
            actual = _layer(c, path, meta[tag])
            if tag != TAG and actual not in checkpoint[name]:
                raise ValueError(f"changed physical layer: {tag} {name}")
            if tag == TAG and not (path / "manifest.json").is_file():
                raise ValueError("missing delta manifest")
            layers[name].append(actual)
    rows = c.execute("""
        SELECT release_id,checksum,row_count,min_date,max_date,metadata
        FROM ctrl.lake.release WHERE dataset='curated.prices_qfq'
        AND quality_status='trusted' AND is_active
    """).fetchall()
    if len(rows) != 1 or rows[0][0] != QFQ:
        raise ValueError("different active qfq release")
    rid, checksum, count, lo, hi, metadata = rows[0]
    files = json.loads(metadata)["files"]
    expected = {x["path"]: [x["size_bytes"], x["sha256"]] for x in files}
    root = store.prices_qfq_glob()
    shared = lake.binding(root, lake.QFQ)
    if len(files) != len(expected) or (not shared and tree(root) != expected):
        raise ValueError("changed qfq file set or content")
    qfq = dict(
        release=rid,
        checksum=checksum,
        rows=count,
        start=str(lo),
        end=str(hi),
        bytes=sum(n for n, _ in expected.values()),
        files=len(files),
        sha256=checkpoint_hash(expected),
    )
    identity = {}
    if shared:
        factor = shared / "warm/exported" / lake.TAG / "factor/factor_value"
        if (qfq != lake.original(shared)["qfq"]
                or lake.binding(factor, lake.FACTOR) != shared
                or lake.factor_layer(factor) not in layers[lake.FACTOR]):
            raise ValueError("incomplete sealed file binding")
        for table in lake.ROWS:
            lake.files(shared, table)
        identity["binding"] = dict(ready=lake.READY, factor=lake.MANIFEST,
                                   predicate=lake.MEMBERS)
    if shared and (shared / "warm/exported" / shared_lake.vm.RAW / shared_lake.MARKER).exists():
        shared_lake.verify_active(shared)
        shared_lake.validate_evidence(c, "ctrl", shared)
        identity["shared_v3"] = shared_lake.READY
        from app.database import (
            legacy_layers,
            market_history,
            originals,
            parquet_registry,
            release_members,
        )

        if ready := legacy_layers.active(shared):
            identity["shared_v4b"] = ready
        if originals.installed(c, "ctrl"):
            if not ready:
                raise ValueError("missing original document parent")
            identity["shared_v4a"] = originals.READY
        if market_history.validate(c, "ctrl", shared):
            if "shared_v4a" not in identity:
                raise ValueError("missing shared control parent")
            identity["shared_v4c"] = market_history.READY
        if members := release_members.active(shared):
            if "shared_v4c" not in identity:
                raise ValueError("missing raw history parent")
            identity["shared_v5a"] = members
        if registry := parquet_registry.active(shared):
            if "shared_v5a" not in identity:
                raise ValueError("missing release membership parent")
            identity["shared_v5files"] = registry
    return dict(
        **identity,
        release=TAG,
        lineage=lineage,
        exports={k: sha(p) for k, p in summaries.items()},
        source={p.name: [p.stat().st_size, sha(p)] for p in (CONTROL, HISTORY)},
        control_parquet=tree(Path("data/control_parquet")),
        layers=layers,
        qfq=qfq,
        duckdb=duckdb.__version__,
        contract="trusted_pure_v1",
    )


def select_sql(name):
    if name == "factor.factor_run":
        # Preserve the run ID, status, parameters, version and release. The large
        # execution diagnostics and error logs belong to the source control plane.
        return "SELECT * EXCLUDE (metadata,error_message) FROM ctrl.factor.factor_run"
    if name == "strategy.backtest_run":
        return (
            "SELECT id,parameters,status,data_version FROM hist.strategy.backtest_run "
            "WHERE id BETWEEN 89 AND 94"
        )
    if name in WARM or name == "market.prices_qfq":
        return "FROM " + name
    return "FROM ctrl." + name


if __name__ == "__main__":
    with source() as con:
        info = inventory(con)
        print("verified", checkpoint_hash(info), {k: len(v) for k, v in info["layers"].items()})
        for t in KEYS:
            print(t, con.execute("DESCRIBE " + select_sql(t)).fetchall()[0][:2])
