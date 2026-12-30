"""Extract a sealed evidence dictionary and verify its lossless control projection."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from math import ceil

from app.database.evidence_parts import SCHEMAS, TABLES, body_sql, collect, digest, split
from app.database.json_bodies import BODY, FIELDS, HISTORY, SEQUENCE, hydrated, view_sql

HOT = {f"metadata.{name}_hot" for name in TABLES}
VIEWS = {f"metadata.{name}" for name in TABLES}


def _insert(c, name, records):
    if records:
        columns = list(zip(*records, strict=True))
        select = ", ".join("unnest(?)" for _ in columns)
        c.execute(f"INSERT INTO stage_{name} SELECT {select}", columns)
        records.clear()


def build(c) -> list[str]:
    """Read only existing refs. Publish one bounded batch per evidence table."""
    rows = defaultdict(list)
    indices = defaultdict(dict)

    def lookup(table, value):
        known = indices[table]
        key = digest(value)
        if key in known:
            part_id, prior = known[key]
            if prior != value:
                raise ValueError("collision in evidence dictionary")
            return part_id
        part_id = -(len(known) + 1)
        rows[table].append((part_id, key, value))
        known[key] = (part_id, value)
        return part_id

    for name, schema in SCHEMAS.items():
        c.execute(f"CREATE TEMP TABLE stage_{name} ({schema})")
    # One streaming read cursor. The writer stores only compact batches, never
    # a temporary table containing the original multi-gigabyte JSON payloads.
    with closing(c.cursor()) as read:
        read.execute("""
            WITH wanted AS (
                SELECT raw_payload id FROM src.raw.vendor_snapshot_refs
                WHERE dataset IN ('hithink_security_reference','baostock_status_history')
                UNION SELECT metadata FROM src.factor.factor_run_refs
            )
            SELECT h.id,h.body FROM src.metadata.json_body_history h
            SEMI JOIN wanted USING (id) WHERE h.body IS NOT NULL
            UNION ALL
            SELECT b.id,b.body FROM src.metadata.json_body b
            SEMI JOIN wanted USING (id) WHERE b.id>0 AND b.body IS NOT NULL
        """)
        while batch := read.fetchmany(8):
            for owner_id, raw in batch:
                if parsed := split(raw):
                    collect(rows, owner_id, parsed, lookup)
            for name in TABLES:
                if len(rows[name]) >= 128:
                    _insert(c, name, rows[name])
    for name, schema in SCHEMAS.items():
        _insert(c, name, rows[name])
        c.execute(f"CREATE TABLE vault.main.{name} ({schema})")
        c.execute(f"INSERT INTO vault.main.{name} SELECT * FROM stage_{name}")
        c.execute(f"DROP TABLE stage_{name}")
    return list(TABLES)


def _prepare_tables(c):
    for table in (BODY, HISTORY):
        if c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"expected an empty candidate dictionary: {table}")
        c.execute(f"DROP TABLE {table}")
    c.execute(f"""
        CREATE TABLE {BODY} (
            id BIGINT PRIMARY KEY DEFAULT nextval('{SEQUENCE}'),
            digest VARCHAR NOT NULL UNIQUE, body JSON, pdf BLOB,
            is_part BOOLEAN NOT NULL DEFAULT false,
            CHECK (
                (id < 0 AND body IS NULL AND pdf IS NULL AND NOT is_part)
                OR (id > 0 AND (
                    (is_part AND body IS NULL AND pdf IS NULL) OR
                    (NOT is_part AND ((body IS NULL) <> (pdf IS NULL)) AND
                     sha256(({hydrated("")})::VARCHAR) = digest)
                ))
            )
        )
    """)
    c.execute(f"""
        CREATE TABLE {HISTORY} (
            id BIGINT PRIMARY KEY CHECK(id < 0), body JSON, pdf BLOB,
            is_part BOOLEAN NOT NULL DEFAULT false,
            CHECK ((is_part AND body IS NULL AND pdf IS NULL)
                OR (NOT is_part AND ((body IS NULL) <> (pdf IS NULL))))
        )
    """)


def install(c, scans: dict[str, str]) -> None:
    """Install into an empty COPY SCHEMA target. Keep all existing reference IDs."""
    if set(scans) != set(TABLES):
        raise ValueError("incomplete sealed evidence table set")
    for name in FIELDS:
        c.execute(f"DROP VIEW {name}")
    _prepare_tables(c)
    for name, schema in SCHEMAS.items():
        if schema == SCHEMAS["evidence_vendor_items"]:
            key = "PRIMARY KEY(part_id), UNIQUE(digest), CHECK(part_id>0)"
        elif name == "evidence_observations":
            key = "PRIMARY KEY(owner_id,ordinal)"
        else:
            key = "PRIMARY KEY(owner_id)"
        c.execute(f"CREATE TABLE metadata.{name}_hot ({schema}, {key})")
        columns = ",".join(col.split()[0] for col in schema.split(", "))
        c.execute(f"""
            CREATE VIEW metadata.{name} AS
            SELECT {columns} FROM {scans[name]}
            UNION ALL SELECT {columns} FROM metadata.{name}_hot
        """)
    for table in (BODY, HISTORY):
        keys = "b.id, b.digest" if table == BODY else "b.id"
        sign = "b.id > 0" if table == BODY else "b.id < 0"
        c.execute(f"""
            INSERT INTO {table}
            SELECT {keys}, CASE WHEN p.owner_id IS NULL THEN b.body END, b.pdf,
                   p.owner_id IS NOT NULL
            FROM src.{table} b LEFT JOIN metadata.evidence_parts p
            ON b.id=p.owner_id AND {sign}
            ORDER BY hash(b.id)
        """)
    for name in FIELDS:
        c.execute(view_sql(name, evidence=True))


def restore_layout(c):
    """Remove evidence-only structures in an empty restore target before create_layout."""
    for name in TABLES:
        if c.execute(f"SELECT 1 FROM metadata.{name}_hot LIMIT 1").fetchone():
            raise ValueError("restore requires an empty candidate")
        c.execute(f"DROP VIEW metadata.{name}")
        c.execute(f"DROP TABLE metadata.{name}_hot")


def is_installed(c, db):
    return bool(c.execute("""
        SELECT count(*) FROM duckdb_tables() WHERE database_name=? AND schema_name='metadata'
        AND table_name='evidence_parts_hot'
    """, [db]).fetchone()[0])


def windows(c, db, *, raw_only=False):
    """Bound the number of large statement revisions decoded together."""
    families = ("vendor", "status", "revision")
    if c.execute(f"""
        SELECT 1 FROM {db}.metadata.evidence_parts
        WHERE kind IS NULL OR kind NOT IN ('vendor','status','revision') LIMIT 1
    """).fetchone():
        raise ValueError("unknown evidence envelope")
    for family in families:
        condition = ""
        if raw_only:
            condition = f"AND owner_id IN (SELECT raw_payload FROM {db}.raw.vendor_snapshot_refs)"
        owners = c.execute(f"""
            SELECT owner_id FROM {db}.metadata.evidence_parts
            WHERE kind=? {condition} ORDER BY owner_id
        """, [family]).fetchall()
        size = 2 if family == "revision" else 192
        for start in range(0, len(owners), size):
            keys = ",".join(str(i) for i, in owners[start:start + size])
            yield f"SELECT unnest([{keys}])::BIGINT"


def restore_rows(c, name):
    """Read sealed, hot and structured evidence without copying the entire lake."""
    target = f"INSERT INTO dst.{name} BY NAME"
    if name == "raw.vendor_snapshot":
        # Stream the original 2+ GiB payload table on the probe side. Rebuild
        # PDF envelopes only after joining each small reference row.
        for table in (BODY, HISTORY):
            condition = "AND id>0" if table == BODY else ""
            c.execute(f"""
                {target}
                SELECT r.* REPLACE ({hydrated("b")} AS raw_payload)
                FROM (SELECT * FROM src.{table} WHERE NOT is_part {condition}) b
                JOIN src.{name}_refs r ON r.raw_payload=b.id
            """)
        c.execute(f"""
            {target} SELECT * REPLACE (NULL::JSON AS raw_payload)
            FROM src.{name}_refs WHERE raw_payload IS NULL
        """)
        for ids_sql in windows(c, "src", raw_only=True):
            c.execute(f"""
                {target} SELECT r.* REPLACE (b.body AS raw_payload)
                FROM src.{name}_refs r JOIN ({body_sql("src", ids_sql)}) b
                ON r.raw_payload=b.id
            """)
    else:
        ids = c.execute(f"SELECT id FROM src.{name}_refs ORDER BY id").fetchall()
        for start in range(0, len(ids), 128):
            lo, hi = ids[start][0], ids[min(start + 127, len(ids) - 1)][0]
            c.execute(f"{target} SELECT * FROM src.{name} WHERE id BETWEEN ? AND ?", [lo, hi])


def _scalar(c, query):
    return c.execute(query).fetchone()[0]


def _inventory(c, db):
    objects = {}
    for kind, key in (("tables", "table_name"), ("indexes", "index_name"),
                      ("sequences", "sequence_name"), ("views", "view_name")):
        public = "AND NOT internal" if kind in ("tables", "views") else ""
        rows = c.execute(f"""
            SELECT schema_name || '.' || {key},sql FROM duckdb_{kind}()
            WHERE database_name=? {public}
        """, [db]).fetchall()
        objects[kind] = dict(rows)
        if len(objects[kind]) != len(rows):
            raise ValueError("ambiguous catalog identifier")
    return objects


def verify_refs(c) -> dict[str, int]:
    """Compare all other physical tables as multisets, plus indexes and sequence DDL."""
    before, after = _inventory(c, "src"), _inventory(c, "dst")
    for inventory in (before, after):
        for name in (BODY, HISTORY):
            inventory["tables"].pop(name)
        for name in FIELDS:
            inventory["views"].pop(name)
    for name in HOT:
        after["tables"].pop(name)
    for name in VIEWS:
        after["views"].pop(name)
    return compare_catalogs(c, before, after)


def compare_catalogs(c, before, after):
    """Callers remove only the relations they independently checked."""
    for kind in before:
        if before[kind] != after[kind]:
            diff = before[kind].items() ^ after[kind].items()
            raise ValueError(f"control {kind} mismatch: {sorted({key for key, _ in diff})}")

    totals = {}
    for name in sorted(before["tables"]):
        if not all(part.isidentifier() for part in name.split(".")):
            raise ValueError("unsupported control identifier")
        quoted = ".".join(f'"{part}"' for part in name.split("."))
        relations = [f"{db}.{quoted}" for db in ("src", "dst")]
        counts = [_scalar(c, f"SELECT count(*) FROM {r}") for r in relations]
        if counts[0] != counts[1]:
            raise ValueError(f"control count mismatch: {name}")
        info = c.execute(f"SELECT * FROM {relations[0]} LIMIT 0").description
        key = 't."id"' if any(d[0] == "id" for d in info) else "t"
        # Hash only to select bounded windows. Every value and multiplicity
        # is checked directly, including NULLs and rows with identical IDs.
        windows = max(1, ceil(counts[0] / 100_000))
        compared = 0
        for i in range(windows):
            where = f"WHERE hash({key}) % {windows}={i}" if windows > 1 else ""
            left, right = (f"SELECT * FROM {r} t {where} ORDER BY ALL" for r in relations)
            n, diff = c.execute(f"""
                SELECT count(*),count(*) FILTER (WHERE a IS DISTINCT FROM b)
                FROM ({left}) a POSITIONAL JOIN ({right}) b
            """).fetchone()
            if diff:
                raise ValueError(f"control data mismatch: {name} window {i}")
            compared += n
        if compared != counts[0]:
            raise ValueError(f"incomplete comparison: {name}")
        totals[name] = compared
    return totals


def _validate_items(c):
    totals = {}
    for name in TABLES:
        totals[name] = _scalar(c, f"SELECT count(*) FROM dst.metadata.{name}")
        if _scalar(c, f"SELECT count(*) FROM dst.metadata.{name}_hot"):
            raise ValueError("unexpected new evidence during migration")
    for name in ("evidence_vendor_items", "evidence_revisions"):
        n, distinct_ids, distinct_digests, lo, hi, invalid = c.execute(f"""
            SELECT count(*),count(DISTINCT part_id),count(DISTINCT digest),min(part_id),
                   max(part_id),count(*) FILTER(WHERE sha256(content) IS DISTINCT FROM digest)
            FROM dst.metadata.{name}
        """).fetchone()
        if n != distinct_ids or n != distinct_digests or invalid or (n and (lo != -n or hi != -1)):
            raise ValueError(f"damaged evidence dictionary: {name}")
    if c.execute("""
        SELECT owner_id FROM dst.metadata.evidence_parts
        GROUP BY owner_id HAVING count(*)<>1 OR owner_id IS NULL LIMIT 1
    """).fetchone():
        raise ValueError("ambiguous evidence owners")
    return totals


def _verify_untouched(c, table):
    """Scan original storage segments directly, avoiding a join on large payloads."""
    expected = {}
    for db in ("src", "dst"):
        rows = {}
        predicate = " AND NOT is_part" if db == "dst" else ""
        actual = f"{db}.{table}"
        # PDF evidence is stored as bytes. Compare binary and JSON digests
        # separately so a NULL, a JSON null and a PDF can never be interchanged.
        last = _scalar(c, f"SELECT max(rowid) FROM {actual}")
        for start in range(0, (last or 0) + 1, 512):
            for key, body, pdf in c.execute(f"""
                SELECT id, sha256(body::VARCHAR), sha256(pdf) FROM {actual}
                WHERE rowid >= {start} AND rowid < {start+512} {predicate}
            """).fetchall():
                rows[key] = body, pdf
        if db == "src":
            expected = rows
        elif any(expected.get(key) != value for key, value in rows.items()):
            raise ValueError(f"changed untouched evidence: {table}")
    return expected


def verify(c) -> dict:
    """Verify every original body, each reconstructed byte string and both ID sets."""
    result = _validate_items(c)
    digests = dict(c.execute(f"SELECT id,digest FROM src.{BODY}").fetchall())
    if digests != dict(c.execute(f"SELECT id,digest FROM dst.{BODY}").fetchall()):
        raise ValueError("evidence digest index changed")
    owners = {row[0] for row in c.execute(
        "SELECT owner_id FROM dst.metadata.evidence_parts"
    ).fetchall()}
    for table in (BODY, HISTORY):
        expected = _verify_untouched(c, table)
        rows = dict(c.execute(f"SELECT id,is_part FROM dst.{table}").fetchall())
        if rows.keys() != expected.keys():
            raise ValueError(f"missing or extra evidence IDs: {table}")
        selected = sorted(i for i in owners if (i < 0) == (table == HISTORY))
        if {i for i, flag in rows.items() if flag} != set(selected):
            raise ValueError(f"evidence reference mismatch: {table}")
        # Only a bounded slice of the raw data is joined. Lists and large
        # revisions are assembled in ID windows, never for two catalogs at once.
        size = 192 if table == HISTORY else 2
        for i in range(0, len(selected), size):
            ids = selected[i:i+size]
            ids_sql = "SELECT unnest([" + ",".join(map(str, ids)) + "])::BIGINT"
            values = body_sql("dst", ids_sql)
            matched, changed = c.execute(f"""
                SELECT count(*),count(*) FILTER(WHERE a.body::VARCHAR IS DISTINCT FROM
                        b.body::VARCHAR OR sha256(b.body::VARCHAR) IS DISTINCT FROM d.digest)
                FROM (SELECT id,body FROM src.{table} WHERE id IN ({ids_sql})) a
                JOIN ({values}) b USING(id) JOIN dst.metadata.json_body d USING(id)
            """).fetchone()
            if matched != len(ids) or changed:
                raise ValueError(f"reconstructed evidence differs at {ids[0]}")
    result["bodies"] = len(digests)
    return result
