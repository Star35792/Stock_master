"""Independent byte and multiset checks for the sealed original files."""

import base64
import hashlib

from app.database import original_parts as parts


def _rows(c, query):
    c.execute(query)
    while rows := c.fetchmany(4):
        yield from rows


def verify_files(c, scans):
    if set(scans) != {n + suffix for n in parts.FAMILIES for suffix in ("", "_dictionary")}:
        raise ValueError("unknown original document layout")
    keys = dict(c.execute("SELECT id,digest FROM src.metadata.json_body").fetchall())
    totals = {}
    for family in parts.FAMILIES:
        pdf = family == "filing"
        column = "pdf" if pdf else "body"
        dictionary = scans[family + "_dictionary"]
        digest, content = c.execute(f"SELECT digests,contents FROM {dictionary}").fetchone()
        if (len(digest) != len(content) or digest != sorted(set(digest))
                or any(hashlib.sha256(data).digest() != key
                       for key, data in zip(digest, content, strict=True))
                or c.execute(f"SELECT count(*) FROM {dictionary}").fetchone() != (1,)):
            raise ValueError("changed fragment dictionary")
        stats = c.execute(f"""
            SELECT count(DISTINCT n),min(n),max(n),min(uses),sum(uses)
            FROM (SELECT n,count(*) uses FROM (
                SELECT unnest(slots) n FROM {scans[family]}
            ) GROUP BY n)
        """).fetchone()
        if (stats[:3] != (len(content), 1, len(content)) or stats[3] < 2
                or c.execute(f"""
                    SELECT 1 FROM {scans[family]} WHERE len(gaps)<>len(slots)+1 LIMIT 1
                """).fetchone()):
            raise ValueError("orphaned or missing fragments")
        del digest, content
        source = "src.metadata.json_body" if family == "parameters" else \
            "src.metadata.json_body_history"
        # Keep only one family, at most 1.45 GB of original bytes in RAM. No
        # generated backup and no deduplication of different document IDs.
        originals = {}
        for owner, raw in _rows(c, f"SELECT id,{column} FROM {source} WHERE {column} IS NOT NULL"):
            if owner in originals:
                raise ValueError("duplicate source")
            originals[owner] = raw if pdf else raw.encode()
        count = len(originals)
        query = parts.cold_scan(scans, family)
        size = 0
        for owner, raw in _rows(c, f"SELECT id,{column} FROM ({query})"):
            data = raw if pdf else raw.encode()
            if originals.pop(owner) != data:
                raise ValueError(f"changed original bytes {owner}")
            size += len(data)
            if pdf:
                data = b'{"pdf_base64": "' + base64.b64encode(data) + b'"}'
            if hashlib.sha256(data).hexdigest() != keys.pop(owner):
                raise ValueError(f"changed original ID or digest {owner}")
        if originals:
            raise ValueError("missing original")
        totals[family] = dict(count=count, bytes=size, fragments=stats[0], references=stats[-1])
        print(family, totals[family], flush=True)
    owners = c.execute("SELECT owner_id FROM src.metadata.evidence_parts").fetchall()
    if len(owners) != len(keys) or {k for k, in owners} != set(keys):
        raise ValueError("incomplete evidence ownership")
    return totals


def verify_control(c):
    from app.database import json_bodies as jb, originals
    from scripts.maintenance import deduplicate_json, evidence_parts

    before, after = (evidence_parts._inventory(c, name) for name in ("src", "dst"))
    for name in jb.FIELDS:
        before["views"].pop(name)
        after["views"].pop(name)
    for name in (jb.BODY, jb.HISTORY):
        before["tables"].pop(name)
    for name in originals.TABLES:
        after["tables"].pop(name)
    for name in originals.VIEWS:
        after["views"].pop(name)
    for name in (originals.BLOCKS, originals.RECIPES):
        if c.execute(f"SELECT 1 FROM dst.{name} LIMIT 1").fetchone():
            raise ValueError("candidate contains unverified writes")
    if c.execute(f"""
        SELECT 1 FROM dst.{originals.INDEX} d FULL JOIN src.{jb.BODY} s USING(id)
        WHERE s.id IS NULL OR d.id IS NULL OR d.digest IS DISTINCT FROM s.digest
        OR d.is_part IS DISTINCT FROM s.is_part OR d.body IS NOT NULL OR d.pdf IS NOT NULL
        OR d.storage<>(CASE WHEN s.is_part THEN 'local' ELSE 'sealed' END)
        LIMIT 1
    """).fetchone():
        raise ValueError("wrong document registry")
    for name in (*jb.FIELDS, jb.HISTORY, jb.BODY):
        shapes = [[(x[0], x[1]) for x in c.execute(
            f"SELECT * FROM {db}.{name} LIMIT 0"
        ).description] for db in ("src", "dst")]
        if shapes[0] != shapes[1]:
            raise ValueError(f"changed public schema {name}")
        if name in jb.FIELDS:
            column = jb.FIELDS[name]
            extra = " OR parameters IS NOT NULL AND p.id IS NULL" if column == "metadata" else ""
            params = (f"LEFT JOIN dst.{originals.INDEX} p ON r.parameters=p.id"
                      if extra else "")
            if c.execute(f"""
                SELECT 1 FROM dst.{name}_refs r
                LEFT JOIN dst.{originals.INDEX} d ON r.{column}=d.id {params}
                WHERE r.{column} IS NOT NULL AND d.id IS NULL {extra} LIMIT 1
            """).fetchone():
                raise ValueError("dangling dictionary reference")
    # All IDs and original SHA-256 digests, including prior structured evidence.
    deduplicate_json._body_digests(c, "dst", True)
    if c.execute(f"""
        SELECT 1 FROM dst_hashes h FULL JOIN dst.{originals.INDEX} i USING(id)
        WHERE i.id IS NULL OR h.id IS NULL OR i.digest IS DISTINCT FROM h.digest LIMIT 1
    """).fetchone():
        raise ValueError("missing or changed original ID")
    n = c.execute("SELECT count(*) FROM dst_hashes").fetchone()[0]
    print("verified original IDs", n, flush=True)
    unchanged = evidence_parts.compare_catalogs(c, before, after)
    return dict(unchanged=unchanged, ids=n, public=verify_public(c))


def verify_public(c):
    """Verify actual native SQL projections against independent original reference rows."""
    from app.database import json_bodies as jb

    counts = {}
    for name, field in jb.FIELDS.items():
        fields = [field] if name == "raw.vendor_snapshot" else [field, "parameters"]
        digests = ", ".join(f"h{i}.digest AS {key}" for i, key in enumerate(fields))
        joins = " ".join(f"LEFT JOIN src.{jb.BODY} h{i} ON s.{key}=h{i}.id"
                         for i, key in enumerate(fields))
        projected = ", ".join(f"sha256(v.{key}::VARCHAR) AS {key}" for key in fields)
        ids = c.execute(f"SELECT id FROM src.{name}_refs ORDER BY id").fetchall()
        if (any(k is None for k, in ids) or len(set(ids)) != len(ids)
                or c.execute(f"SELECT count(*) FROM dst.{name}").fetchone() != (len(ids),)):
            raise ValueError("invalid public ID inventory")
        size = 512 if name == "raw.vendor_snapshot" else 48
        for start in range(0, len(ids), size):
            group = ids[start:start+size]
            lo, hi = group[0][0], group[-1][0]
            n, diff = c.execute(f"""
                SELECT count(*),count(*) FILTER (WHERE a IS DISTINCT FROM b)
                FROM (
                    SELECT s.* REPLACE ({digests}) FROM src.{name}_refs s {joins}
                    WHERE s.id BETWEEN {lo} AND {hi} ORDER BY s.id
                ) a POSITIONAL JOIN (
                    SELECT v.* REPLACE ({projected}) FROM dst.{name} v
                    WHERE v.id BETWEEN {lo} AND {hi} ORDER BY v.id
                ) b
            """).fetchone()
            if n != len(group) or diff:
                raise ValueError(f"changed public {name} at {lo}..{hi}")
        counts[name] = len(ids)
        print("public", name, len(ids), flush=True)
    return counts


def verify_definitions(c, root, scans):
    """Compare against a fresh schema, including canonicalized SQL after reopening."""
    import tempfile
    from pathlib import Path

    from scripts.maintenance import evidence_parts, original_control
    from scripts.maintenance.control_archive_checks import literal

    previous = c.execute("SELECT current_database()").fetchone()[0]
    with tempfile.TemporaryDirectory(dir=root, prefix=".schema-") as tmp:
        path = Path(tmp) / "schema.duckdb"
        c.execute(f"ATTACH {literal(path)} AS expected")
        try:
            c.execute("COPY FROM DATABASE src TO expected (SCHEMA); USE expected")
            original_control.install(c, scans)
            c.execute("CHECKPOINT expected")
        finally:
            c.execute("USE " + '"' + previous.replace('"', '""') + '"')
            c.execute("DETACH expected")
        c.execute(f"ATTACH {literal(path)} AS expected (READ_ONLY)")
        try:
            desired = evidence_parts._inventory(c, "expected")
            actual = evidence_parts._inventory(c, "dst")
            for kind in desired:
                if desired[kind] != actual[kind]:
                    changed = desired[kind].items() ^ actual[kind].items()
                    raise ValueError(f"unexpected {kind}: {sorted({k for k, v in changed})}")
        finally:
            c.execute("DETACH expected")
