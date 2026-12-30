"""Offline switch of large control tables to Parquet, or back to native tables.

Run from backend/ with all writers stopped. The default is a read-only inventory.
--apply builds one checked replacement next to the source. Repeat after new
writes to fold hot rows into Parquet. --restore --apply reverses the layout.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

import duckdb

from app.config.settings import settings
from app.database import lake_binding as lake
from app.database.control_archive import FACTOR, KEYS, STATUS
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance.control_archive_checks import (
    Connection,
    SharedArchive,
    archive_files,
    digest,
    literal,
    tables,
    validate_keys,
    verify,
)

_GIB = 1 << 30


def _rename(con: Connection, source: str, target: str) -> None:
    """DuckDB requires dropping explicit indexes before renaming the table."""
    schema, table = source.split(".")
    indexes = con.execute("""
        SELECT index_name, sql FROM duckdb_indexes()
        WHERE database_name=current_database() AND schema_name=? AND table_name=?
    """, [schema, table]).fetchall()
    for name, _ in indexes:
        escaped = name.replace('"', '""')
        con.execute(f'DROP INDEX {schema}."{escaped}"')
    con.execute(f"ALTER TABLE {source} RENAME TO {target.split('.')[1]}")
    for _, sql in indexes:
        con.execute(sql.replace(source + "(", target + "("))


def _export(con: Connection, name: str, path: Path, owner: Path) -> None:
    order = "factor_name, factor_version, trade_date, symbol" if name == FACTOR else (
        "symbol, trade_date, id"
    )
    con.execute(f"""
        COPY (SELECT * FROM src.{name} ORDER BY {order}) TO {literal(path)}
        (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 65536)
    """)
    with path.open("rb+") as file:
        os.fsync(file.fileno())
    con.execute(f"""
        INSERT INTO control_archive.files
        SELECT ?, ?, ?, count(*), ? FROM src.{name}
    """, [name, path.as_posix(), digest(path), owner.as_posix()])


def _fold_shared(con, previous, files, owner):
    """Fold only inserts. Keep promoted IDs in hot storage behind their mask."""
    if len(previous):
        con.execute("DROP TABLE control_archive.deltas")
    con.execute("CREATE TABLE control_archive.deltas AS FROM control_archive.files LIMIT 0")
    con.execute("INSERT INTO control_archive.files FROM src.control_archive.files")
    con.execute("INSERT INTO control_archive.masked_factor FROM src.control_archive.masked_factor")
    con.execute(f"""
        INSERT INTO {FACTOR}_hot SELECT * FROM src.{FACTOR}_hot
        SEMI JOIN control_archive.masked_factor USING (id)
    """)
    for name, path in files.items():
        union = f"SELECT * FROM src.{name}_hot"
        if name in previous:
            union += f" UNION ALL SELECT * FROM read_parquet({literal(previous[name])})"
        query = f"SELECT * FROM ({union})"
        if name == FACTOR:
            query += " ANTI JOIN control_archive.masked_factor USING (id)"
        con.execute(f"COPY ({query}) TO {literal(path)} (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)")
        with path.open("rb+") as stream:
            os.fsync(stream.fileno())
        con.execute(f"""
            INSERT INTO control_archive.deltas
            SELECT ?, ?, ?, count(*), ? FROM read_parquet({literal(path)})
        """, [name, path.as_posix(), digest(path), owner.as_posix()])
    for name, query in lake.control_views(owner.parent, files).items():
        con.execute(f"CREATE OR REPLACE VIEW {name} AS {query}")


def _build(
    con: Connection, names: set[str], archived: bool, files: dict[str, Path], owner: Path,
    previous=None
) -> None:
    # Copy just the catalog: constraints, defaults, sequences and all indexes.
    # Neither large table's native data/index pages enter the compact database.
    con.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
    con.execute("USE dst")
    if isinstance(previous, SharedArchive):
        if files:
            for name in sorted(names):
                con.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
            _fold_shared(con, previous, files, owner)
            return
        if len(previous):
            con.execute("DROP TABLE control_archive.deltas")
    if archived:
        for name in KEYS:
            con.execute(f"DROP VIEW {name}")
        con.execute("DROP VIEW control_archive.visible_factor")
        con.execute("DROP TABLE control_archive.masked_factor")
        con.execute("DROP TABLE control_archive.files")
        con.execute("DROP SCHEMA control_archive")
    if bool(files) != archived:
        for name in KEYS:
            hot = name + "_hot"
            if files:
                _rename(con, name, hot)
            else:
                _rename(con, hot, name)
    for name in sorted(names):
        con.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
    if not files:
        for name in KEYS:
            con.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
        return

    con.execute("CREATE SCHEMA control_archive")
    con.execute("""
        CREATE TABLE control_archive.files (
            name VARCHAR PRIMARY KEY, path VARCHAR NOT NULL,
            sha256 VARCHAR NOT NULL, row_count BIGINT NOT NULL, owner_db VARCHAR NOT NULL
        )
    """)
    con.execute("CREATE TABLE control_archive.masked_factor (id BIGINT PRIMARY KEY)")
    for name, path in files.items():
        _export(con, name, path, owner)
    con.execute(f"""
        CREATE VIEW control_archive.visible_factor AS
        SELECT * FROM read_parquet({literal(files[FACTOR])}, hive_partitioning=false)
        ANTI JOIN control_archive.masked_factor USING (id)
    """)
    con.execute(f"""
        CREATE VIEW {FACTOR} AS SELECT * FROM {FACTOR}_hot
        UNION ALL BY NAME SELECT * FROM control_archive.visible_factor
    """)
    con.execute(f"""
        CREATE VIEW {STATUS} AS SELECT * FROM {STATUS}_hot
        UNION ALL BY NAME
        SELECT * FROM read_parquet({literal(files[STATUS])}, hive_partitioning=false)
    """)


def _clean_stat(path: Path) -> os.stat_result:
    if Path(str(path) + ".wal").exists():
        raise ValueError(f"WAL exists, checkpoint and stop writers first: {path}")
    return path.stat()


def _configure(con: Connection, source: Path, work: Path) -> None:
    con.execute("SET threads=3; SET memory_limit='8GB'; SET preserve_insertion_order=true")
    con.execute(f"SET temp_directory={literal(work / 'spill')}")
    con.execute("SET max_temp_directory_size='16GiB'")
    con.execute(f"ATTACH {literal(source)} AS src (READ_ONLY)")


def _switch(db: Path, work: Path, restore: bool, report: dict) -> None:
    original = _clean_stat(db)
    candidate = work / "candidate.duckdb"
    root = db.parent / "control_parquet"
    if root.resolve() != root:
        raise ValueError("archive directory must not be redirected")
    generation = uuid.uuid4().hex
    files = {} if restore else {n: root / f"{generation}-{n}.parquet" for n in KEYS}
    if any(path.exists() for path in files.values()):
        raise FileExistsError("archive generation already exists")
    published = False
    try:
        with duckdb.connect() as con:
            _configure(con, db, work)
            previous = archive_files(con, "src", db)
            if not previous and restore:
                report["result"] = "already native"
                return
            if isinstance(previous, SharedArchive) and not restore and not con.execute(f"""
                SELECT id FROM src.{STATUS}_hot
                UNION ALL SELECT id FROM src.{FACTOR}_hot
                    ANTI JOIN src.control_archive.masked_factor USING (id) LIMIT 1
            """).fetchone():
                report["result"] = "already archived"
                return
            if previous and not restore and not any(
                con.execute(f"SELECT 1 FROM src.{name} LIMIT 1").fetchone()
                for name in [*(n + "_hot" for n in KEYS), "control_archive.masked_factor"]
            ):
                report["result"] = "already archived"
                return
            names = tables(con, "src") - {n + ("_hot" if previous else "") for n in KEYS}
            for name in KEYS:
                validate_keys(con, name)
            if files:
                root.mkdir(exist_ok=True)
            con.execute(f"ATTACH {literal(candidate)} AS dst")
            _build(con, names, bool(previous), files, db, previous)
            con.execute("CHECKPOINT dst")
        _clean_stat(candidate)
        # Validate a *reopened* catalog under different aliases from production.
        with duckdb.connect() as con:
            _configure(con, db, work)
            con.execute(f"ATTACH {literal(candidate)} AS dst (READ_ONLY)")
            report["verified_rows"] = verify(con, names)
            if archive_files(con, "dst", db) != files:
                raise ValueError("unexpected Parquet manifest")
            table = "deltas" if isinstance(previous, SharedArchive) else "files"
            report["new_files"] = dict(con.execute(
                f"SELECT name, sha256 FROM dst.control_archive.{table}"
            ).fetchall()) if files else {}
        report["new_db_bytes"] = _clean_stat(candidate).st_size
        report["new_parquet_bytes"] = sum(path.stat().st_size for path in files.values())
        current = _clean_stat(db)
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (
            original.st_ino, original.st_size, original.st_mtime_ns
        ):
            raise ValueError("database changed during migration")
        os.replace(candidate, db)
        published = True
        report["result"] = "restored" if restore else "archived"
    finally:
        # Never guess which files are live after an interrupted replace.
        if not published and candidate.exists():
            for path in files.values():
                path.unlink(missing_ok=True)
    # These files belong exclusively to the replaced catalog. Only the
    # checksummed manifest in that catalog grants permission to retire them.
    for path in previous.values():
        path.unlink()


def migrate(db: Path, *, apply: bool = False, restore: bool = False) -> dict:
    db = db.resolve(strict=True)
    with duckdb_write_lock(db.parent / "duckdb_write.lock", timeout_seconds=0):
        initial = _clean_stat(db).st_size
        with duckdb.connect() as con:
            con.execute(f"ATTACH {literal(db)} AS src (READ_ONLY)")
            previous = archive_files(con, "src", db)
            sizes = {
                name: con.execute(f"SELECT count(*) FROM src.{name}").fetchone()[0]
                for name in KEYS
            }
        # Allow for a replacement file, large native indexes on restore
        # and the capped sort workspace. The original is never duplicated.
        old_files = sum(p.stat().st_size for p in previous.values())
        spill = min(16 * _GIB, max(128 << 20, initial + old_files))
        required = initial + old_files + spill + sum(sizes.values()) * (320 if restore else 64)
        report = {
            "database": str(db),
            "db_bytes": initial,
            "parquet_bytes": old_files,
            "rows": sizes,
            "free_bytes": shutil.disk_usage(db.parent).free,
            "estimated_scratch_bytes": required,
            "result": "preview",
        }
        if apply:
            if report["free_bytes"] < required:
                raise OSError("insufficient migration space")
            with tempfile.TemporaryDirectory(dir=db.parent, prefix=".parquet-build-") as work:
                _switch(db, Path(work), restore, report)
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, default=Path(settings.metadata_db_path))
    parser.add_argument("--apply", action="store_true", help="replace after verification")
    parser.add_argument("--restore", action="store_true", help="return to native tables")
    args = parser.parse_args()
    print(json.dumps(migrate(args.db_path, apply=args.apply, restore=args.restore), indent=2))


if __name__ == "__main__":
    main()
