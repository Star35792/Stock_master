"""从只读控制库发布温层增量，按业务键继承同值行，登记新分区并核对回读。

启用历史登记后，默认以当前已验证发布为父层。--standalone 用于明确需要独立快照的场景。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from app.database import incremental_members, lake_binding, parquet_registry
from app.repositories.warm_layer import WarmLayerStore
from scripts.maintenance import incremental_catalog, warm_publication as publication
from scripts.maintenance.partition_reuse import delta_source, reference_rows, reuse_export

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = BACKEND_DIR / "data" / "stock_master.duckdb"
DEFAULT_WARM_ROOT = BACKEND_DIR / "data" / "warm" / "exported"


EXPORT_TABLES = [
    ("market", "daily_bar", "trade_date"),
    ("raw", "daily_bar", "trade_date"),
    ("market", "adjustment_factor", "trade_date"),
    ("factor", "factor_value", "trade_date"),
    ("raw", "corporate_action", "ex_date"),
    ("fundamental", "financial_statement", "report_date"),
    ("raw", "financial_payload", "report_date"),
]


@dataclass
class ExportResult:
    schema: str
    table: str
    row_count: int
    min_date: datetime.date | None
    max_date: datetime.date | None
    output_dir: Path
    manifest_path: Path
    files: list[Path]
    inherited: int = 0
    source: str | None = None
    frozen_members: dict | None = None


def _table_fingerprint(
    con: duckdb.DuckDBPyConnection,
    schema: str,
    table: str,
    date_column: str,
    relation: str | None = None,
) -> dict[str, Any]:
    row = con.execute(
        f"""
        SELECT COUNT(*), MIN({date_column}), MAX({date_column})
        FROM {relation or f'{schema}.{table}'}
        """
    ).fetchone()
    return {
        "row_count": int(row[0]),
        "min_date": str(row[1]) if row[1] else None,
        "max_date": str(row[2]) if row[2] else None,
    }


def _file_checksum(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8192), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def export_table(
    con: duckdb.DuckDBPyConnection,
    *,
    schema: str,
    table: str,
    date_column: str,
    warm_root: Path,
    release_tag: str,
    relation: str | None = None,
    inherited: int = 0,
    origin: str | None = None,
) -> ExportResult:
    """把一张表按年月分区导出为 Parquet，并写 manifest。"""
    output_dir = warm_root / release_tag / schema / table
    if output_dir.exists():
        raise FileExistsError(f"release table already exists; use a new release tag: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=False)

    fingerprint = _table_fingerprint(con, schema, table, date_column, relation)
    logger.info(
        "导出 %s.%s: %s 行, %s ~ %s",
        schema,
        table,
        fingerprint["row_count"],
        fingerprint["min_date"],
        fingerprint["max_date"],
    )

    physical, refs = relation or f"{schema}.{table}", None
    data = warm_root.parent.parent
    if parquet_registry.receipt(data):
        physical, refs = reference_rows(con, data, f"{schema}.{table}", physical, date_column)
    copy_sql = f"""
        COPY (
            SELECT *,
                   year({date_column}) AS trade_year,
                   month({date_column}) AS trade_month
            FROM {physical}
        )
        TO {lake_binding.sql_path(output_dir.as_posix())}
        (FORMAT PARQUET, PARTITION_BY (trade_year, trade_month),
         ROW_GROUP_SIZE 100000, COMPRESSION UNCOMPRESSED)
    """
    con.execute(copy_sql)

    files = sorted(output_dir.rglob("*.parquet"))
    logger.info("%s.%s 已写入 %s 个 parquet 文件到 %s", schema, table, len(files), output_dir)

    file_manifest = [
        {
            "path": str(file.relative_to(warm_root)),
            "size": file.stat().st_size,
            "sha256": _file_checksum(file),
        }
        for file in files
    ]

    reuse_export(warm_root, output_dir, file_manifest)
    manifest = {
        "schema": schema,
        "table": table,
        "release_tag": release_tag,
        "inherited_rows": inherited,
        "exported_at": datetime.now(UTC).isoformat(),
        "source_db": origin or str(DEFAULT_DB_PATH.resolve()),
        **fingerprint,
        "partition_columns": ["trade_year", "trade_month"],
        "files": file_manifest,
    }
    manifest_path = output_dir / "manifest.json"
    if refs:
        manifest["frozen_members"] = refs
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("manifest 已写入 %s", manifest_path)

    return ExportResult(
        schema=schema,
        table=table,
        row_count=fingerprint["row_count"],
        min_date=fingerprint["min_date"],
        max_date=fingerprint["max_date"],
        output_dir=output_dir,
        manifest_path=manifest_path,
        files=files,
        inherited=inherited,
        source=relation,
        frozen_members=refs,
    )


def verify_export(
    con: duckdb.DuckDBPyConnection,
    result: ExportResult,
) -> bool:
    """按原列序、类型、重复次数与父层继承行数核对逻辑回读。"""
    logger.info("校验 %s.%s ...", result.schema, result.table)
    scan = ("read_parquet(" + lake_binding.sql_path([p.as_posix() for p in result.files])
            + ", hive_partitioning=false)")
    if result.frozen_members:
        scan = incremental_members.restore(
            result.output_dir.parents[4], f"{result.schema}.{result.table}",
            scan, result.frozen_members,
        )
    parquet_count = con.execute(f"SELECT count(*) FROM {scan}").fetchone()[0]
    source_count = con.execute(f"SELECT COUNT(*) FROM {result.schema}.{result.table}").fetchone()[0]
    expected = result.source or f"{result.schema}.{result.table}"
    ok = result.row_count == parquet_count and parquet_count + result.inherited == source_count
    if ok:
        ok = incremental_catalog.same_rows(con, scan, expected, parquet_count)
    if ok:
        logger.info(
            "校验通过，%s.%s 源表 %s 行，本次写入 %s 行，继承 %s 行",
            result.schema,
            result.table,
            source_count,
            parquet_count,
            result.inherited,
        )
    else:
        logger.error(
            "校验失败: %s.%s 源表 %s 行 != Parquet %s 行",
            result.schema,
            result.table,
            source_count,
            parquet_count,
        )
    return ok


def write_table(con, release, summary, schema, table, date_column, *,
                snapshot=False, computed=False, origin=None):
    """Common path for control rows, computed factors and gated valuation pages."""
    name = f"{schema}.{table}"
    parent = summary["base_release_tag"]
    relation, inherited = name, 0
    delta = parent and not snapshot
    if delta:
        store = WarmLayerStore(release.parents[1])
        relation, inherited = delta_source(con, store, parent, schema, table, computed=computed)
        if inherited:
            summary.setdefault("inherited_rows", {})[name] = inherited
        if not con.execute(f"SELECT 1 FROM {relation} LIMIT 1").fetchone():
            if con.execute(f"SELECT count(*) FROM {name}").fetchone()[0] != inherited:
                raise ValueError("invalid inherited row count")
            return 0
    result = export_table(
        con, schema=schema, table=table, date_column=date_column, warm_root=release.parent,
        release_tag=release.name, relation=relation, inherited=inherited, origin=origin,
    )
    if not verify_export(con, result):
        raise ValueError(f"warm export verification failed: {name}")
    summary["tables"].append({
        "schema": schema, "table": table, "mode": "delta" if delta else "snapshot",
        "row_count": result.row_count, "min_date": result.min_date, "max_date": result.max_date,
        "output_dir": str(result.output_dir.relative_to(release.parents[2])),
        "manifest": str(result.manifest_path.relative_to(release.parents[2])),
    })
    return result.row_count


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="导出 DuckDB 大表到 Parquet 温层")
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help="源 DuckDB 路径",
    )
    parser.add_argument(
        "--warm-root",
        default=str(DEFAULT_WARM_ROOT),
        help="Parquet 温层输出根目录",
    )
    parser.add_argument(
        "--release-tag",
        default=datetime.now(UTC).strftime("%Y%m%d-%H%M%S"),
        help="本次导出 release tag",
    )
    parser.add_argument(
        "--base-release-tag",
        help="可选父 release；用于把控制面热窗口发布为可继承历史的 partial release",
    )
    parser.add_argument("--standalone", action="store_true", help="显式导出无父层的独立快照")
    parser.add_argument(
        "--snapshot-table",
        action="append",
        default=[],
        metavar="SCHEMA.TABLE",
        help=(
            "父 release 存在时，显式声明本次完整覆盖父层的表；"
            "未声明的已导出表按 delta 与父层合并。可重复传入。"
        ),
    )
    parser.add_argument(
        "--include-table",
        action="append",
        choices=[f"{schema}.{table}" for schema, table, _ in EXPORT_TABLES],
        metavar="SCHEMA.TABLE",
        help="只导出指定表；可重复传入，用于父 release 上的局部修订",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = Path(args.db_path)
    warm_root = Path(args.warm_root).absolute()
    selected = set(args.include_table or [])
    snapshots = set(args.snapshot_table)
    parent = args.base_release_tag
    if not db_path.is_file() or (args.standalone and parent):
        logger.error("数据库不存在或独立快照与父层选项冲突")
        return 1
    if selected and (not parent or selected & snapshots):
        logger.error("局部导出必须指定父层，不支持将热窗口声明为完整快照")
        return 1
    if snapshots - {f"{s}.{t}" for s, t, _ in EXPORT_TABLES}:
        logger.error("未知完整快照表")
        return 1
    try:
        enrolled = parquet_registry.receipt(warm_root.parent.parent) is not None
        auto = enrolled and not parent and not args.standalone
        if auto:
            parent = WarmLayerStore(warm_root.parent).latest_release_tag
            if not parent:
                raise ValueError("missing registered parent")
        summary = dict(
            release_tag=args.release_tag, base_release_tag=parent, partial_release=bool(parent),
            inherited_rows={}, db_path=str(db_path.resolve()), warm_root=str(warm_root),
            tables=[], all_ok=True,
        )
        with publication.draft(warm_root, args.release_tag, parent, current=auto) as release:
            with duckdb.connect(str(db_path), read_only=True) as con:
                lake_binding.validate_control(con)
                con.execute("SET threads=2; SET preserve_insertion_order=false")
                for schema, table, date_column in EXPORT_TABLES:
                    name = f"{schema}.{table}"
                    if selected and name not in selected:
                        continue
                    write_table(
                        con, release, summary, schema, table, date_column,
                        snapshot=name in snapshots, origin=str(db_path.resolve()),
                    )
            publication.publish(release, summary)
            logger.info("汇总已写入 %s", release / "export_summary.json")
            return 0
    except Exception:
        logger.exception("发布温层失败 %s", args.release_tag)
        return 1


if __name__ == "__main__":
    sys.exit(main())
