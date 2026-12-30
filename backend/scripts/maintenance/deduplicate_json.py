"""Offline DuckDB JSON migration. Preview, prepare one candidate, then verify and publish.

Run from backend/. The original file remains authoritative until atomic replace.
--restore prepares the inverse layout, including all writes made since migration.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

import duckdb

from app.config.settings import settings
from app.database import originals
from app.database.json_bodies import BODY, FIELDS, HISTORY, SEQUENCE, create_layout, hydrated
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance import evidence_parts as parts
from scripts.maintenance.control_archive_checks import (
    dictionary_view,
    digest,
    evidence_layout,
    literal,
)
from scripts.maintenance.parquet_control_plane import _clean_stat, _configure


def _layout(c, catalog):
    tables = {row[0] for row in c.execute("""
        SELECT schema_name || '.' || table_name FROM duckdb_tables()
        WHERE database_name=? AND NOT internal
    """, [catalog]).fetchall()}
    views = dict(c.execute("""
        SELECT schema_name || '.' || view_name, sql FROM duckdb_views()
        WHERE database_name=? AND NOT internal
    """, [catalog]).fetchall())
    if evidence_layout(c, catalog, tables, views):
        tables.difference_update(parts.HOT)
    shared = BODY in tables
    if shared != (HISTORY in tables):
        raise ValueError("incomplete JSON dictionary")
    for name, field in FIELDS.items():
        physical = name + "_refs" if shared else name
        if physical not in tables or (name in views) != shared:
            raise ValueError(f"incomplete layout: {name}")
        if shared:
            sql = views.pop(name)
            if not dictionary_view(name, sql):
                raise ValueError(f"unexpected view: {name}")
        columns = dict((d[0], str(d[1])) for d in c.execute(
            f"SELECT * FROM {catalog}.{name} LIMIT 0"
        ).description)
        if columns.get(field) != "JSON" or (
            name == "factor.factor_run" and "release_id" not in columns
        ):
            raise ValueError(f"upgrade original schema before migration: {name}")
        tables.remove(physical)
    tables.discard(BODY)
    tables.discard(HISTORY)
    return shared, tables, views


def _keys(c, catalog, name):
    count, ids, maximum = c.execute(
        f"SELECT count(*), count(DISTINCT id), max(id) FROM {catalog}.{name}"
    ).fetchone()
    seq = name.replace(".", "_") + "_id_seq"
    start = c.execute("""
        SELECT start_value FROM duckdb_sequences()
        WHERE database_name=? AND schema_name='main' AND sequence_name=?
    """, [catalog, seq]).fetchone()
    if count != ids or not start or start[0] <= (maximum or 0):
        raise ValueError(f"duplicate/null IDs or unsafe sequence: {name}")
    return count


def _history(c, values):
    # Exact envelope and PDF magic. Preserve every other raw document verbatim.
    c.execute(f"""
        INSERT INTO {HISTORY}
        WITH decoded AS (
            SELECT id, body, CASE WHEN starts_with(body::VARCHAR, '{{"pdf_base64": "JVBER')
                AND ends_with(body::VARCHAR, '"}}')
                THEN try(from_base64(substr(body::VARCHAR, 17, length(body::VARCHAR)-18)))
                END AS pdf FROM ({values}) AS t(id,body)
        ), checked AS (
            SELECT id, body, CASE WHEN substr(hex(pdf),1,10)='255044462D'
                AND ({hydrated("d")})::VARCHAR=body::VARCHAR THEN pdf END AS binary_pdf
            FROM decoded d
        ) SELECT id, CASE WHEN binary_pdf IS NULL THEN body END, binary_pdf FROM checked
        ORDER BY hash(id)
    """)


def _load(c):
    # The two origins can use identical business IDs and share the same body.
    # Rank only narrow keys. Write the large sealed column once, in a single INSERT.
    origins = {**FIELDS, "parameters": "parameters"}
    def table(origin):
        return "factor.factor_run" if origin == "parameters" else origin

    keys = " UNION ALL ".join(
        f"SELECT '{name}' AS origin, id, sha256({col}::VARCHAR) AS digest FROM src.{table(name)}"
        for name, col in origins.items()
    )
    c.execute(f"CREATE TEMP TABLE keys_by_id AS {keys}")
    c.execute("""
        CREATE TEMP TABLE originals AS
        SELECT -row_number() OVER (ORDER BY origin, id) AS ref, origin, id, digest
        FROM (
            SELECT DISTINCT ON (digest) * FROM keys_by_id
            WHERE digest IS NOT NULL ORDER BY digest, origin, id
        )
    """)
    c.execute(f"INSERT INTO {BODY}(id, digest) SELECT ref, digest FROM originals")
    values = " UNION ALL ".join(
        f"SELECT k.ref, s.{col} FROM src.{table(name)} s JOIN originals k "
        f"ON k.id=s.id AND k.origin='{name}'" for name, col in origins.items()
    )
    _history(c, values)
    for name, col in FIELDS.items():
        extra, join = "", ""
        if name == "factor.factor_run":
            extra = ", p.id AS parameters"
            join = f"LEFT JOIN {BODY} p ON p.digest=sha256(s.parameters::VARCHAR)"
        c.execute(f"""
            INSERT INTO {name}_refs BY NAME
            SELECT s.* REPLACE (b.id AS {col}{extra}) FROM src.{name} s
            JOIN keys_by_id k ON k.id=s.id AND k.origin='{name}'
            LEFT JOIN {BODY} b ON b.digest=k.digest {join}
        """)


def _build(c, candidate, tables, restore):
    c.execute(f"ATTACH {literal(candidate)} AS dst")
    c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
    c.execute("USE dst")
    evidence = restore and parts.is_installed(c, "src")
    if evidence:
        parts.restore_layout(c)
    documents = evidence and originals.installed(c, "src")
    create_layout(c.execute, restore=restore, restore_originals=documents)
    if documents:
        from scripts.maintenance.original_control import uninstall

        uninstall(c)
        c.execute(f"DROP SEQUENCE {SEQUENCE}")
    for name in sorted(tables):
        c.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
    if restore:
        for name in FIELDS:
            if evidence:
                parts.restore_rows(c, name)
            else:
                c.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
    else:
        _load(c)
    c.execute("CHECKPOINT dst")


def _ddl(c, catalog):
    result = []
    for kind, key in [("tables", "table_name"), ("indexes", "table_name"),
                      ("sequences", "sequence_name")]:
        for schema, obj, sql in c.execute(f"""
            SELECT schema_name, {key}, sql FROM duckdb_{kind}()
            WHERE database_name=?
        """, [catalog]).fetchall():
            full = f"{schema}.{obj}"
            if full in (BODY, HISTORY, "main." + SEQUENCE) or full in parts.HOT | originals.TABLES:
                continue
            for name, col in FIELDS.items():
                if full == name + "_refs":
                    sql = sql.replace(full + "(", name + "(")
                    sql = sql.replace(f"{col} BIGINT", f"{col} JSON")
                    sql = sql.replace("parameters BIGINT", "parameters JSON")
            result.append(sql)
    return sorted(result)


def _body_digests(c, db, binary):
    # Hash large bodies in one streaming scan. Join only id + digest, never
    # the multi-gigabyte raw payloads of two catalogs at the same time.
    value = hydrated("h") if binary else "h.body"
    evidence = parts.is_installed(c, db)
    # Read physical rowid windows so a single vector cannot expand 2048 PDFs.
    c.execute(f"CREATE TEMP TABLE {db}_hashes (id BIGINT, digest VARCHAR)")
    for name in [HISTORY, BODY]:
        source = f"{db}.{name}"
        if originals.installed(c, db):
            # Sealed views have no stable rowid. Their files are explicitly
            # bounded by the offline writer. Hash in the streaming projection.
            scope = "id>0 AND NOT is_part" if name == BODY else "NOT is_part"
            c.execute(f"""
                INSERT INTO {db}_hashes SELECT id,sha256(({value})::VARCHAR)
                FROM {source} h WHERE {scope}
            """)
            continue
        maximum = c.execute(f"SELECT max(rowid) FROM {source}").fetchone()[0]
        chunk = 512 if binary else 8192
        for start in range(0, (maximum or 0) + 1, chunk):
            where = "AND id>0" if name == BODY else ""
            if evidence:
                where += " AND NOT is_part"
            c.execute(f"""
                INSERT INTO {db}_hashes
                SELECT id, sha256(({value})::VARCHAR) FROM {source} h
                WHERE rowid >= {start} AND rowid < {start+chunk} {where}
            """)
    if evidence:
        for ids_sql in parts.windows(c, db):
            query = parts.body_sql(db, ids_sql)
            c.execute(f"""
                INSERT INTO {db}_hashes SELECT id,sha256(body::VARCHAR) FROM ({query})
            """)
        if c.execute(f"""
            WITH markers AS (
                SELECT id FROM {db}.{HISTORY} WHERE is_part
                UNION ALL SELECT id FROM {db}.{BODY} WHERE is_part
            )
            SELECT 1 FROM markers m FULL JOIN {db}.metadata.evidence_parts p
            ON m.id=p.owner_id WHERE m.id IS NULL OR p.owner_id IS NULL LIMIT 1
        """).fetchone():
            raise ValueError("invalid evidence projection")
        c.execute(f"CREATE UNIQUE INDEX {db}_body_ids ON {db}_hashes(id)")
    if c.execute(f"""
        SELECT 1 FROM {db}.{BODY} b FULL JOIN {db}_hashes h USING (id)
        WHERE h.id IS NULL OR b.id IS NULL OR h.digest IS DISTINCT FROM b.digest LIMIT 1
    """).fetchone():
        raise ValueError("corrupt JSON dictionary")


def _verify(c, restore, *, upgrade=False):
    source, tables, views = _layout(c, "src")
    if upgrade:
        views = {k: v for k, v in views.items() if k not in (
            "control_archive.visible_factor", "market.security_status_event"
        )}
        shared, others, output = _layout(c, "dst")
        for key in ("control_archive.visible_factor", "market.security_status_event"):
            output.pop(key)
        if not source or not shared or (others, output) != (tables, views):
            raise ValueError("invalid shared layout")
    elif source != restore or _layout(c, "dst") != (not source, tables, views):
        raise ValueError("catalog layout mismatch")
    left, right = _ddl(c, "src"), _ddl(c, "dst")
    if left != right:
        raise ValueError(f"DDL mismatch: {sorted(set(left) ^ set(right))[:4]}")
    binary = {}
    for db, shared in (("src", source), ("dst", not source or upgrade)):
        if shared:
            binary[db] = "pdf" in [d[0] for d in c.execute(
                f"SELECT * FROM {db}.{HISTORY} LIMIT 0").description]
            _body_digests(c, db, binary[db])
    rows = {}
    for name in sorted(tables | FIELDS.keys()):
        if upgrade and name == "control_archive.files":
            continue
        shapes, queries, sizes = [], [], []
        for db in ("src", "dst"):
            rel = f"{db}.{name}"
            info = c.execute(f"SELECT * FROM {rel} LIMIT 0").description
            shapes.append([(item[0], item[1]) for item in info])
            if name in FIELDS:
                sizes.append(_keys(c, db, name))
                col = FIELDS[name]
                # Compare each ID, every non-body column, NULL and exact UTF-8 digest.
                fields = [col] + (["parameters"] if name == "factor.factor_run" else [])
                joins, hashes = [], []
                for field in fields:
                    if db in binary and (field == col or binary[db]):
                        alias = "h_" + field
                        joins.append(f"LEFT JOIN {db}_hashes {alias} ON r.{field}={alias}.id")
                        hashes.append(
                            f"CASE WHEN r.{field} IS NOT NULL AND {alias}.id IS NULL "
                            f"THEN error('missing body') ELSE {alias}.digest END AS {field}"
                        )
                    else:
                        hashes.append(f"sha256(r.{field}::VARCHAR) AS {field}")
                table = rel + "_refs" if db in binary else rel
                queries.append(f"SELECT r.* REPLACE ({','.join(hashes)}) "
                               f"FROM {table} r {' '.join(joins)} ORDER BY r.id")
            else:
                sizes.append(c.execute(f"SELECT count(*) FROM {rel}").fetchone()[0])
                queries.append(f"SELECT * FROM {rel}")
        if shapes[0] != shapes[1] or sizes[0] != sizes[1]:
            raise ValueError(f"shape or count mismatch: {name}")
        total, diff = c.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE a IS DISTINCT FROM b)
            FROM ({queries[0]}) a POSITIONAL JOIN ({queries[1]}) b
        """).fetchone()
        if total != sizes[0] or diff:
            raise ValueError(f"content mismatch: {name} ({diff})")
        rows[name] = total
    if not restore:
        refs = " UNION ".join(
            f"SELECT {col} id FROM dst.{name}_refs WHERE {col} IS NOT NULL"
            for name, col in FIELDS.items()
        )
        refs += (" UNION SELECT parameters FROM dst.factor.factor_run_refs "
                 "WHERE parameters IS NOT NULL")
        if c.execute(f"""
            SELECT 1 FROM dst.{BODY} b FULL JOIN ({refs}) r ON b.id=r.id
            FULL JOIN dst_hashes h ON h.id=b.id
            WHERE b.id IS NULL OR r.id IS NULL OR h.id IS NULL OR (b.id < 0 AND b.body IS NOT NULL)
               OR h.digest IS DISTINCT FROM b.digest
            LIMIT 1
        """).fetchone():
            raise ValueError("orphan, missing or corrupt JSON body")
    return rows


def _stamp(db):
    info = _clean_stat(db)
    return info.st_ino, info.st_size, info.st_mtime_ns


def migrate(db: Path, *, prepare=False, publish=None, restore=False):
    if db.is_symlink() or (prepare and publish):
        raise ValueError("invalid path or action")
    db = db.resolve(strict=True)
    staged = db.with_name(db.name + ".json-candidate")
    with duckdb_write_lock(db.parent / "duckdb_write.lock", timeout_seconds=0):
        original = _stamp(db)
        report = {"bytes": original[1], "result": "preview"}
        with tempfile.TemporaryDirectory(dir=db.parent, prefix=".json-build-") as folder:
            work = Path(folder)
            with duckdb.connect() as c:
                _configure(c, db, work)
                shared, tables, _ = _layout(c, "src")
                report["shared"] = shared
                report["rows"] = {k: _keys(c, "src", k) for k in FIELDS}
                if shared:
                    report["bodies"] = c.execute(f"SELECT count(*) FROM src.{BODY}").fetchone()[0]
                if not (prepare or publish) or shared != restore:
                    return report
                if shutil.disk_usage(work).free < max(32 << 30, original[1] * 4):
                    raise OSError("insufficient workspace")
                if prepare:
                    if staged.exists() or staged.is_symlink():
                        raise FileExistsError(staged)
                    candidate = work / "candidate.duckdb"
                    _build(c, candidate, tables, restore)
                else:
                    candidate = staged
                    if candidate.is_symlink() or candidate.stat().st_nlink != 1:
                        raise ValueError("unexpected candidate link")
                    if digest(candidate) != publish:
                        raise ValueError("unexpected candidate fingerprint")
            before = _stamp(candidate)
            with duckdb.connect() as c:
                _configure(c, db, work)
                c.execute(f"ATTACH {literal(candidate)} AS dst (READ_ONLY)")
                report["verified"] = _verify(c, restore)
                owner = "src" if restore else "dst"
                report["bodies"] = c.execute(f"SELECT count(*) FROM {owner}.{BODY}").fetchone()[0]
            report.update(source=digest(db), candidate=digest(candidate), new_bytes=before[1])
            if _stamp(db) != original or _stamp(candidate) != before:
                raise ValueError("database changed during migration")
            if prepare:
                candidate.rename(staged)
                report["result"] = "prepared"
            else:
                if report["candidate"] != publish:
                    raise ValueError("candidate changed")
                os.replace(candidate, db)
                report["result"] = "published"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, default=Path(settings.metadata_db_path))
    parser.add_argument("--restore", action="store_true")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--prepare", action="store_true")
    actions.add_argument("--publish", metavar="VERIFIED_SHA256")
    args = parser.parse_args()
    print(json.dumps(migrate(args.db_path, prepare=args.prepare,
                             publish=args.publish, restore=args.restore), indent=2))
