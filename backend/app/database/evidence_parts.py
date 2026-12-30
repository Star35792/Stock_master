"""Lossless decompositions of three control-plane evidence envelopes."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from itertools import groupby

from sqlalchemy import text
from sqlalchemy.engine import Connection

DICTIONARY = "part_id BIGINT, digest VARCHAR, content VARCHAR"
SCHEMAS = {
    "evidence_vendor_items": DICTIONARY,
    "evidence_revisions": DICTIONARY,
    "evidence_observations": (
        "owner_id BIGINT, ordinal INTEGER, observation_round BIGINT, "
        "observed_at VARCHAR, vendor_ids BIGINT[]"
    ),
    "evidence_status": (
        "owner_id BIGINT, days DATE[], trade_flags VARCHAR, st_flags VARCHAR, vendor_code VARCHAR"
    ),
    "evidence_parts": (
        "owner_id BIGINT, kind VARCHAR, head VARCHAR, tail VARCHAR, revision_id BIGINT"
    ),
}
TABLES = tuple(SCHEMAS)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _status(rows, fields):
    if not isinstance(rows, list):
        return None
    days, trade, st = [], [], []
    with_code = fields == ["date", "code", "tradestatus", "isST"]
    code = None
    for row in rows:
        if not isinstance(row, list) or len(row) != (4 if with_code else 3):
            return None
        if with_code:
            if not isinstance(row[1], str) or (code is not None and code != row[1]):
                return None
            code = row[1]
        day, flag, special = row[0], row[-2], row[-1]
        if flag not in ("0", "1") or special not in ("0", "1"):
            return None
        if (not isinstance(day, str) or len(day) != 10
                or date.fromisoformat(day).isoformat() != day):
            return None
        days.append(day)
        trade.append(flag)
        st.append(special)
    return days, "".join(trade), "".join(st), json.dumps(code) if code is not None else None


def _items(items):
    if not isinstance(items, list) or not items:
        return None
    result = []
    for item in items:
        if not isinstance(item, dict):
            return None
        if list(item) == ["observation_round", "observed_at_utc", "vendor_item"]:
            number, stamp, vendor = item.values()
            if number is not None and (type(number) is not int or not 0 <= number < 2**63):
                return None
            if not isinstance(stamp, str) or not isinstance(vendor, dict):
                return None
            result.append((number, json.dumps(stamp), json.dumps(vendor)))
        elif "thscode" in item and "vendor_item" not in item:
            result.append((None, None, json.dumps(item)))
        else:
            return None
    return result


def split(raw: str):
    """Keep arbitrary formatting, malformed rows and edge cases in original storage."""
    if ('"statement_revision_binding": {' not in raw and '"items": [' not in raw
            and '"rows": [' not in raw):
        return None
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return None
        if "statement_revision_binding" in obj:
            key, kind = "revisions", "revision"
            value = obj["statement_revision_binding"][key]
            if not isinstance(value, dict):
                return None
            detail = json.dumps(value)
        elif "captured_at_utc" in obj and "offset" in obj and "items" in obj:
            key, kind = "items", "vendor"
            value = obj[key]
            detail = _items(value)
        elif "request" in obj and (
            obj.get("fields") in (["date", "tradestatus", "isST"],
                                  ["date", "code", "tradestatus", "isST"])
            or (obj.get("fields") == [] and obj.get("rows") == [])
        ):
            key, kind = "rows", "status"
            value = obj[key]
            detail = _status(value, obj["fields"])
        else:
            return None
        if detail is None or json.dumps(obj, allow_nan=False) != raw:
            return None
        start = raw.index(f'"{key}": ') + len(key) + 4
        payload = detail if kind == "revision" else json.dumps(value)[1:-1]
        if kind != "revision":
            start += 1
        if not raw.startswith(payload, start):
            return None
        return kind, raw[:start], raw[start + len(payload):], detail
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def collect(rows, owner_id, parsed, lookup):
    kind, head, tail, data = parsed
    revision = None
    if kind == "revision":
        revision = lookup("evidence_revisions", data)
    elif kind == "status":
        rows["evidence_status"].append((owner_id, *data))
    else:
        for ordinal, ((number, stamp), group) in enumerate(groupby(data, lambda x: x[:2])):
            ids = [lookup("evidence_vendor_items", entry[2]) for entry in group]
            rows["evidence_observations"].append((owner_id, ordinal, number, stamp, ids))
    rows["evidence_parts"].append((owner_id, kind, head, tail, revision))


def enabled(conn: Connection) -> bool:
    return bool(conn.scalar(text("""
        SELECT count(*) FROM duckdb_columns()
        WHERE database_name=current_database() AND schema_name='metadata'
        AND table_name='json_body' AND column_name='is_part'
    """)))


_RENDER = """
    CAST(p.head || coalesce(CASE
        WHEN p.kind='revision' THEN rev.content
        WHEN p.kind='status' AND len(s.days)=0 THEN ''
        WHEN p.kind='status' AND len(s.days)=len(s.trade_flags) AND len(s.days)=len(s.st_flags)
        THEN array_to_string(list_transform(
            list_zip(s.days, string_split(s.trade_flags,''), string_split(s.st_flags,'')),
            t -> concat('["', t[1], '", ', coalesce(s.vendor_code || ', ', ''),
                        '"', t[2], '", "', t[3], '"]')
        ), ', ')
        WHEN p.kind='vendor' THEN array_to_string(list_transform(o.batches, g ->
            array_to_string(list_transform(g.vendor_ids, k -> concat(
                CASE WHEN g.observed_at IS NULL THEN ''
                     ELSE '{"observation_round": ' ||
                          coalesce(g.observation_round::VARCHAR,'null') ||
                          ', "observed_at_utc": ' || g.observed_at || ', "vendor_item": ' END,
                coalesce(CASE WHEN k<0 THEN items.frozen[-k] ELSE items.fresh[k] END,
                         error('missing vendor item')),
                CASE WHEN g.observed_at IS NULL THEN '' ELSE '}' END
            )), ', ')
        ), ', ')
    END, error('missing evidence part')) || p.tail AS JSON)
"""


def _joins(prefix):
    return f"""
        LEFT JOIN {prefix}revisions rev ON rev.part_id=p.revision_id
        LEFT JOIN {prefix}status s ON p.owner_id=s.owner_id
        LEFT JOIN (
            SELECT owner_id, list(struct_pack(
                vendor_ids:=vendor_ids, observed_at:=observed_at,
                observation_round:=observation_round
            ) ORDER BY ordinal) batches
            FROM {prefix}observations GROUP BY owner_id
        ) o ON p.owner_id=o.owner_id
        CROSS JOIN (
            SELECT CASE WHEN count(*) FILTER(part_id<0) <> -min(part_id) FILTER(part_id<0)
                        THEN error('invalid sealed evidence ids')
                        ELSE list(content ORDER BY part_id DESC) FILTER(part_id<0) END frozen,
                   CASE WHEN count(*) FILTER(part_id>0) <> max(part_id) FILTER(part_id>0)
                        THEN error('invalid hot evidence ids')
                        ELSE list(content ORDER BY part_id) FILTER(part_id>0) END fresh
            FROM {prefix}vendor_items
        ) items
    """


def body_sql(db: str = "", ids_sql: str | None = None) -> str:
    """Reassemble only the requested envelopes. Keep the payload out of the join."""
    prefix = (db + "." if db else "") + "metadata.evidence_"
    guard = f"WHERE p.owner_id IN ({ids_sql})" if ids_sql else ""
    return f"""
        SELECT p.owner_id AS id, {_RENDER} AS body
        FROM {prefix}parts p {_joins(prefix)} {guard}
    """


def raw_view(original, *, unified=False):
    documents = "metadata.original_payload" if unified else """(
            SELECT id, body, pdf, is_part FROM metadata.json_body WHERE id > 0
            UNION ALL SELECT id, body, pdf, is_part FROM metadata.json_body_history
        )"""
    # Keep the assembly in the outer projection so ID and batch predicates
    # run first. Only a single matching observation needs to hydrate on reads.
    return f"""
        CREATE VIEW raw.vendor_snapshot AS
        SELECT r.* REPLACE (CASE
            WHEN r.raw_payload IS NULL THEN NULL
            WHEN b.id IS NULL THEN error('missing JSON body')
            WHEN b.is_part THEN {_RENDER}
            ELSE {original}
        END AS raw_payload)
        FROM raw.vendor_snapshot_refs r LEFT JOIN {documents} b ON r.raw_payload=b.id
        LEFT JOIN metadata.evidence_parts p ON r.raw_payload=p.owner_id
        {_joins("metadata.evidence_")}
    """


def _append(conn, table, records):
    if not records:
        return
    values = {f"col{i}": list(col) for i, col in enumerate(zip(*records, strict=True))}
    types = [declaration.split()[1] for declaration in SCHEMAS[table].split(", ")]
    columns = ", ".join(f"unnest(CAST(:{key} AS {typ}[]))"
                        for key, typ in zip(values, types, strict=True))
    conn.execute(text(f"INSERT INTO metadata.{table}_hot SELECT {columns}"), values)


def _item_ids(conn, table, values):
    pending = {}
    for value in values:
        key = digest(value)
        if pending.setdefault(key, value) != value:
            raise ValueError("evidence digest collision")
    known = {}
    for part_id, key, content in conn.execute(text(f"""
        SELECT part_id, digest, content FROM metadata.{table}
        WHERE digest IN (SELECT unnest(:keys))
    """), {"keys": list(pending)}):
        if pending.pop(key) != content:
            raise ValueError("corrupt evidence item")
        known[content] = part_id
    if pending:
        last = conn.scalar(text(f"SELECT coalesce(max(part_id),0) FROM metadata.{table}_hot"))
        additions = []
        for key, content in pending.items():
            last += 1
            known[content] = last
            additions.append((last, key, content))
        _append(conn, table, additions)
    return known


def read(conn, body_id):
    query = body_sql(ids_sql="SELECT :body_id")
    return conn.execute(
        text(f"SELECT body::VARCHAR FROM ({query})"), {"body_id": body_id}
    ).scalar_one()


def store(conn, raw, key, *, registry="metadata.json_body"):
    parsed = split(raw)
    if parsed is None:
        return None
    kind, _, _, data = parsed
    known = {}
    if kind == "vendor":
        known = _item_ids(conn, "evidence_vendor_items", (entry[2] for entry in data))
    elif kind == "revision":
        known = _item_ids(conn, "evidence_revisions", [data])
    if registry not in {"metadata.json_body", "metadata.original_index"}:
        raise ValueError("unexpected registry")
    owner = conn.scalar(text(f"""
        INSERT INTO {registry}(digest, is_part) VALUES (:key, true) RETURNING id
    """), {"key": key})
    rows = {table: [] for table in TABLES}
    collect(rows, owner, parsed, lambda table, value: known[value])
    for name, entries in rows.items():
        _append(conn, name, entries)
    if read(conn, owner) != raw:
        raise ValueError("evidence readback differs from submitted JSON")
    return owner
