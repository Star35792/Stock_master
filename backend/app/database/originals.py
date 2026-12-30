"""Original ID and digest registry, sealed payloads and transactional incoming parts."""

import hashlib
from pathlib import Path

from sqlalchemy import text

from app.database import evidence_parts, json_bodies, original_parts as parts, sealed_lake

ROOT = Path("shared_lake/v4a")
READY = "99a6a106e7749ab070a3e5b3724bffd1b65de32ab693b326bff38667377d7c0b"
INDEX = "metadata.original_index"
RECIPES = "metadata.original_recipes"
BLOCKS = "metadata.original_blocks"
TABLES = {INDEX, RECIPES, BLOCKS}
VIEWS = {json_bodies.BODY, json_bodies.HISTORY, "metadata.original_dictionaries",
         "metadata.original_payload"}


def installed(c, catalog):
    c.execute("""
        SELECT 1 FROM duckdb_tables() WHERE database_name=? AND schema_name='metadata'
        AND table_name='original_index'
    """, [catalog])
    return bool(c.fetchone())


def validate(c, catalog, data):
    from app.database import legacy_layers, shared_lake

    info = sealed_lake.read(data / ROOT, READY)
    if (info["parent"] != legacy_layers.READY or info["evidence"] != shared_lake.READY
            or shared_lake.view_digest(c, catalog) != info["views"]):
        raise ValueError("changed original document views or parent")
    sealed_lake.scans(data / ROOT, info)
    return info


def enabled(conn):
    return bool(conn.scalar(text("""
        SELECT 1 FROM duckdb_tables() WHERE database_name=current_database()
        AND schema_name='metadata' AND table_name='original_index'
    """)))


def _documents(scans, family):
    # Positive ordinals address the frozen dictionary. Negative ones belong to
    # the local transaction. Read the dictionary once for both generations.
    pdf = family == "filing"
    pick = "list_select(d.contents, list_transform(r.slots, s -> if(s>0,s,0)))"
    selected = f"""list_transform(list_zip({pick}, r.hot), t ->
        coalesce(t[1], t[2], error('missing original fragment')))"""
    value = parts.render("r.gaps", selected, pdf=pdf)
    columns = f"NULL::JSON AS body, {value} AS pdf" if pdf else \
        f"{value} AS body, NULL::BLOB AS pdf"
    return f"""
        SELECT r.id, {columns}, false AS is_part FROM (
            SELECT id,gaps,slots,[]::BLOB[] AS hot FROM {scans[family]}
            UNION ALL
            SELECT t.id,t.gaps,t.slots,h.blocks FROM {RECIPES} t
            JOIN (
                SELECT a.id, list(b.content ORDER BY a.pos) AS blocks
                FROM (
                    SELECT id, unnest(slots) AS slot, generate_subscripts(slots,1) AS pos
                    FROM {RECIPES} WHERE family='{family}'
                ) a LEFT JOIN {BLOCKS} b ON a.slot=b.slot GROUP BY a.id
            ) h USING(id)
            WHERE t.family='{family}'
        ) r CROSS JOIN {scans[family + "_dictionary"]} d
    """


def view_queries(scans):
    dictionaries = " UNION ALL ".join(
        f"""SELECT '{f}' AS family, digests, contents FROM {scans[f + '_dictionary']}"""
        for f in parts.FAMILIES
    )
    documents = " UNION ALL ".join(_documents(scans, family) for family in parts.FAMILIES)
    return {
        "metadata.original_dictionaries": dictionaries,
        "metadata.original_payload": f"""
            {documents}
            UNION ALL
            SELECT owner_id AS id, NULL::JSON AS body, NULL::BLOB AS pdf, true AS is_part
            FROM metadata.evidence_parts WHERE owner_id < 0
            UNION ALL
            SELECT id,body,pdf,is_part FROM {INDEX} WHERE storage='local'
        """,
        json_bodies.HISTORY: "SELECT * FROM metadata.original_payload WHERE id<0",
        json_bodies.BODY: f"""
            SELECT id,digest,body,pdf,is_part FROM {INDEX} WHERE id<0
            UNION ALL
            SELECT p.id,i.digest,p.body,p.pdf,p.is_part FROM metadata.original_payload p
            JOIN {INDEX} i USING(id) WHERE p.id>0
        """,
    }


def _dictionaries(conn):
    # The only cached data are immutable, receipt-pinned files. Never cache
    # transaction-local IDs or assume a rolled-back ID still exists.
    cache = conn.info.setdefault("stock_master_frozen_fragments", {})
    return cache


def _freeze(conn, family):
    cached = _dictionaries(conn)
    if family not in cached:
        keys, values = conn.execute(text("""
            SELECT digests, contents FROM metadata.original_dictionaries WHERE family=:family
        """), {"family": family}).one()
        result = {}
        for slot, (key, value) in enumerate(zip(keys, values, strict=True), 1):
            if key in result or hashlib.sha256(value).digest() != key:
                raise ValueError("damaged original fragment dictionary")
            result[key] = (slot, value)
        cached[family] = result
    return cached[family]


def _store(conn, key, data, family):
    pdf = family == "filing"
    spans = list(parts.spans(data, pdf=pdf))
    if not spans or (len(spans) == 1 and spans[0][:2] == (0, len(data))):
        return None
    frozen = _freeze(conn, family)
    needed = {h for _, _, h in spans if h not in frozen}
    hot = {}
    if needed:
        hot = {bytes(digest): (slot, content) for digest, slot, content in conn.execute(
            text(f"""
                SELECT digest,slot,content FROM {BLOCKS}
                WHERE digest IN (SELECT unnest(CAST(:keys AS BLOB[])))
            """), {"keys": list(needed)},
        )}
    new = []
    last = conn.scalar(text(f"SELECT coalesce(min(slot),0) FROM {BLOCKS}"))

    def resolve(digest, value):
        entry = frozen.get(digest) or hot.get(digest)
        if entry is None:
            slot = last - len(new) - 1
            material = bytes(value)
            hot[digest] = (slot, material)
            new.append({"slot": slot, "digest": digest, "content": material})
            return slot
        if entry[1] != value:
            raise ValueError("original fragment collision or damaged content")
        return entry[0]

    gaps, slots = parts.split(data, pdf=pdf, resolve=resolve)
    if new:
        conn.execute(text(f"""
            INSERT INTO {BLOCKS} (slot,digest,content) VALUES (:slot,:digest,:content)
        """), new)
    owner = conn.scalar(text(f"""
        INSERT INTO {INDEX}(digest,storage) VALUES (:key,'recipe') RETURNING id
    """), {"key": key})
    conn.execute(text(f"""
        INSERT INTO {RECIPES} VALUES (:owner, :family, :gaps, :slots)
    """), {"owner": owner, "family": family, "gaps": gaps, "slots": slots})
    return owner


def _matches(conn, owner, raw):
    if conn.scalar(text("""
        SELECT 1 FROM metadata.evidence_parts WHERE owner_id=:owner
    """), {"owner": owner}):
        return evidence_parts.read(conn, owner) == raw
    source = json_bodies.HISTORY if owner < 0 else json_bodies.BODY
    return conn.execute(text(f"""
        SELECT ({json_bodies.hydrated("j")})::VARCHAR=:raw FROM {source} j WHERE id=:id
    """), {"raw": raw, "id": owner}).scalar_one_or_none()


def intern(conn, raw, key, *, parameter):
    row = conn.scalar(text(f"SELECT id FROM {INDEX} WHERE digest=:key"), {"key": key})
    if row is not None:
        if not _matches(conn, row, raw):
            raise ValueError("JSON body digest collision or damaged content")
        return row
    pdf = json_bodies.pdf_bytes(raw)
    if pdf is None:
        owner = evidence_parts.store(conn, raw, key, registry=INDEX)
        if owner is not None:
            return owner
    family = "filing" if pdf is not None else ("parameters" if parameter else "response")
    owner = _store(conn, key, pdf if pdf is not None else raw.encode(), family)
    if owner is None:
        return conn.scalar(text(f"""
            INSERT INTO {INDEX}(digest,body,pdf) VALUES (:key, :body, :pdf) RETURNING id
        """), {"key": key, "body": None if pdf is not None else raw, "pdf": pdf})
    if not _matches(conn, owner, raw):
        raise ValueError("changed original after encoding")
    return owner
