"""Read-only checks for the control-plane Parquet migration."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import duckdb

from app.database import lake_binding as lake
from app.database.control_archive import FACTOR, KEYS, STATUS
from app.database.evidence_parts import TABLES
from app.database.json_bodies import BODY, FIELDS, HISTORY

Connection = duckdb.DuckDBPyConnection


def literal(path: Path) -> str:
    value = path.as_posix()
    if any(c in value for c in "*?[]"):
        raise ValueError("archive paths must not contain glob patterns")
    return "'" + value.replace("'", "''") + "'"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tables(con: Connection, catalog: str) -> set[str]:
    rows = con.execute("""
        SELECT schema_name || '.' || table_name FROM duckdb_tables()
        WHERE database_name=? AND NOT internal AND schema_name <> 'control_archive'
    """, [catalog]).fetchall()
    names = {row[0] for row in rows}
    if not all(re.fullmatch(r"\w+\.\w+", name) for name in names):
        raise ValueError("unsupported table identifier")
    return names


class SharedArchive(dict[str, Path]):
    """Only disposable delta files appear in the mapping. Never own lake assets."""

    def __bool__(self):
        return True


def evidence_layout(con, catalog, tables, views, data=None):
    """Normalize only recognized layouts, after verifying every view definition."""
    from app.database import originals

    if originals.TABLES & tables or originals.VIEWS & views.keys():
        if (not originals.TABLES.issubset(tables) or not originals.VIEWS.issubset(views)
                or {BODY, HISTORY} & tables):
            raise ValueError("incomplete original document layout")
        tables.difference_update(originals.TABLES)
        tables.update((BODY, HISTORY))
        for name in originals.VIEWS:
            views.pop(name)
    expected = {f"metadata.{name}" for name in TABLES}
    hot = {name + "_hot" for name in expected}
    marked = con.execute("""
        SELECT count(*) FROM duckdb_columns() WHERE database_name=?
        AND schema_name='metadata' AND table_name IN ('json_body','json_body_history')
        AND column_name='is_part' AND data_type='BOOLEAN'
    """, [catalog]).fetchone()[0]
    if not (marked or expected.intersection(views) or hot.intersection(tables)):
        return False
    if (marked != 2 or not expected.issubset(views) or not hot.issubset(tables)
            or not {BODY, HISTORY}.issubset(tables) or not FIELDS.keys() <= views.keys()):
        raise ValueError("incomplete evidence layout")
    if data is None:
        path = con.execute("SELECT path FROM duckdb_databases() WHERE database_name=?",
                           [catalog]).fetchone()[0]
        data = Path(path).absolute().parent
    from app.database.shared_lake import validate_evidence

    validate_evidence(con, catalog, data)
    for name in expected:
        views.pop(name)
    return True


def dictionary_view(name, sql):
    return name + "_refs" in sql and (
        (HISTORY in sql and BODY + " " in sql)
        or (name == "raw.vendor_snapshot" and "metadata.original_payload" in sql)
    )


def archive_files(con: Connection, catalog: str, owner: Path) -> dict[str, Path]:
    root = owner.parent / "control_parquet"
    names = tables(con, catalog)
    views = {row[0]: row[1] for row in con.execute("""
        SELECT schema_name || '.' || view_name, sql FROM duckdb_views()
        WHERE database_name=? AND NOT internal
    """, [catalog]).fetchall()}
    from app.database import market_history

    if market_history.validate(con, catalog, owner.parent):
        for name in market_history.KEYS:
            if name + "_hot" not in names:
                raise ValueError("missing control write table")
            views.pop(name)
            views.pop(market_history.base(name))
    evidence_layout(con, catalog, names, views, owner.parent)
    if BODY in names or views.keys() & FIELDS.keys():
        for name in FIELDS:
            sql = views.pop(name, "")
            if (
                BODY not in names or name + "_refs" not in names
                or HISTORY not in names or not dictionary_view(name, sql)
            ):
                raise ValueError("incomplete JSON reference layout")
    if not views and names.issuperset(KEYS):
        return {}
    if set(views) != {*KEYS, "control_archive.visible_factor"} or not all(
        name + "_hot" in names for name in KEYS
    ):
        raise ValueError("unsupported views or incomplete control-plane layout")
    def manifest(table):
        return con.execute(
            f"SELECT name, path, sha256, row_count, owner_db FROM {catalog}.control_archive.{table}"
        ).fetchall()

    records = manifest("files")
    shared = any(r[2] == lake.READY for r in records)
    if shared:
        expected = (owner.parent / lake.GENERATION / "READY.json").as_posix()
        if sorted(records) != sorted(
            (key, expected, lake.READY, lake.ROWS[key], owner.as_posix()) for key in KEYS
        ):
            raise ValueError("invalid shared archive manifest or owner")
        lake.receipt(owner.parent)
        has_delta = con.execute("""
            SELECT count(*) FROM duckdb_tables() WHERE database_name=?
            AND schema_name='control_archive' AND table_name='deltas'
        """, [catalog]).fetchone()[0]
        records = manifest("deltas") if has_delta else []
    files = {}
    for name, location, expected, rows, owner_db in records:
        if owner_db != owner.as_posix():
            raise ValueError("archive owner mismatch: do not migrate a catalog copy")
        path = Path(location)
        view = "control_archive.visible_factor" if name == FACTOR else STATUS
        if (
            name not in KEYS
            or path.resolve().parent != root
            or path.is_symlink()
            or not re.fullmatch(r"[a-f0-9]{32}-" + re.escape(name) + r"\.parquet", path.name)
            or literal(path) not in views[view]
            or digest(path) != expected
            or con.execute(f"SELECT count(*) FROM read_parquet({literal(path)})").fetchone()[0]
            != rows
        ):
            raise ValueError(f"invalid archive file or checksum: {path}")
        files[name] = path
    if shared:
        if has_delta and files.keys() != KEYS.keys():
            raise ValueError("incomplete shared delta manifest")
        # Generate DuckDB's canonical SQL via temporary views, so an altered
        # predicate or an extra file cannot silently change the sealed row set.
        prior = con.execute("SELECT current_database()").fetchone()[0]
        try:
            con.execute(f"USE {catalog}")
            for key, query in lake.control_views(owner.parent, files).items():
                con.execute(f"CREATE TEMP VIEW verify_lake_view AS {query}")
                sql = con.execute("""
                    SELECT sql FROM duckdb_views() WHERE temporary AND view_name='verify_lake_view'
                """).fetchone()[0]
                con.execute("DROP VIEW verify_lake_view")
                # DuckDB removes quotes from DATE type names on checkpoint.
                expected_sql = sql.split(" AS ", 1)[1].replace(' AS "DATE")', ' AS DATE)')
                if expected_sql != views[key].split(" AS ", 1)[1]:
                    raise ValueError(f"unexpected shared view: {key}")
        finally:
            con.execute('USE "' + prior.replace('"', '""') + '"')
        return SharedArchive(files)
    if files.keys() != KEYS.keys():
        raise ValueError("incomplete Parquet manifest")
    return files


def validate_keys(con: Connection, name: str) -> None:
    """Legacy CTAS databases can have nullable columns and no primary key."""
    keys = KEYS[name]
    missing = " OR ".join(f"{key} IS NULL" for key in keys)
    count, ids, invalid, maximum = con.execute(f"""
        SELECT count(*), count(DISTINCT id), count(*) FILTER (WHERE {missing}), max(id)
        FROM src.{name}
    """).fetchone()
    if count != ids or invalid:
        raise ValueError(f"null or duplicate id / null business key: {name}")
    seq = name.replace(".", "_") + "_id_seq"
    sequence = con.execute("""
        SELECT start_value FROM duckdb_sequences()
        WHERE database_name='src' AND schema_name='main' AND sequence_name=?
    """, [seq]).fetchone()
    if not sequence or sequence[0] <= (maximum or 0):
        raise ValueError(f"missing or unsafe sequence: {seq}")
    # Keep a real unique key on the write table even in pre-ORM databases.
    schema, table = name.split(".")
    physical = table if name in tables(con, "src") else table + "_hot"
    unique = con.execute("""
        SELECT constraint_column_names FROM duckdb_constraints()
        WHERE database_name='src' AND schema_name=? AND table_name=?
            AND constraint_type IN ('UNIQUE', 'PRIMARY KEY')
        UNION ALL
        SELECT string_split(trim(expressions, '[]'), ', ') FROM duckdb_indexes()
        WHERE database_name='src' AND schema_name=? AND table_name=? AND is_unique
    """, [schema, physical, schema, physical]).fetchall()
    if not any(tuple(cols) == keys for (cols,) in unique):
        raise ValueError(f"missing unique business key: {name}")
    if con.execute(f"""
        SELECT 1 FROM src.{name} GROUP BY {', '.join(keys)} HAVING count(*) > 1 LIMIT 1
    """).fetchone():
        raise ValueError(f"duplicate business key: {name}")


def _ddl(con: Connection, catalog: str) -> list[str]:
    statements = []
    for objects in ["tables", "indexes", "sequences"]:
        for (sql,) in con.execute(f"""
            SELECT sql FROM duckdb_{objects}()
            WHERE database_name=? AND schema_name <> 'control_archive'
        """, [catalog]).fetchall():
            for logical in KEYS:
                sql = sql.replace(logical + "_hot(", logical + "(")
            statements.append(sql)
    return sorted(statements)


def verify(con: Connection, names: set[str]) -> dict[str, int]:
    """Reopen both files, compare full DDL and every value (including NULLs).

    Unchanged tables are copied in scan order. The two logical views can
    reorder rows, so sort those by their validated unique id before comparing.
    Positional comparison also detects changes to multiplicity.
    """
    before, after = _ddl(con, "src"), _ddl(con, "dst")
    if before != after:
        delta = sorted(set(before).symmetric_difference(after))
        raise ValueError(f"table/index/sequence mismatch: {delta[:4]}")
    counts = {}
    for name in sorted(names | KEYS.keys()):
        for catalog in ("src", "dst"):
            columns = con.execute(f"SELECT * FROM {catalog}.{name} LIMIT 0").description
            shape = [(c[0], c[1]) for c in columns]
            if catalog == "src":
                source_shape = shape
            elif shape != source_shape:
                raise ValueError(f"schema changed: {name}")
        sort = " ORDER BY id" if name in KEYS else ""
        total, differences = con.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE a IS DISTINCT FROM b)
            FROM (SELECT * FROM src.{name}{sort}) a
            POSITIONAL JOIN (SELECT * FROM dst.{name}{sort}) b
        """).fetchone()
        for catalog in ("src", "dst"):
            size = con.execute(f"SELECT count(*) FROM {catalog}.{name}").fetchone()[0]
            if size != total or differences:
                raise ValueError(f"row mismatch for {name}: {size=}, {total=}, {differences=}")
        counts[name] = total
    return counts
