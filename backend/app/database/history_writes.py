"""Copy-on-write for control rows shared with a sealed lake.

Only SQLAlchemy DML on one of eight mapped tables is routed. Native set-based
writers must declare their affected scope. Reads keep the logical name.
"""

from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache

import duckdb
from sqlalchemy import MetaData, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter, ClauseElement

from app.database import market_history as history, raw_history

_RECEIVED = "stock_master_raw_batches"
_TOUCHED = "stock_master_promoted_history"
_CHECK = "stock_master_history_keys"
_PREPARED = "stock_master_prepared_bars"
_RANGES = "stock_master_frozen_date_limits"
_ROUTED = "stock_master_routed_tables"


def target(conn, name):
    if name not in history.KEYS:
        raise ValueError(name)
    if conn.dialect.name != "duckdb":
        return name
    routed = conn.info.setdefault(_ROUTED, set())
    if name in routed:
        return name + "_hot"
    sql = conn.scalar(text("""
        SELECT sql FROM duckdb_views() WHERE database_name=current_database()
        AND schema_name||'.'||view_name=:name
    """), {"name": name})
    if sql is None:
        return name
    if history.base(name) not in sql or name + "_hot" not in sql or history.MASKS not in sql:
        raise ValueError(f"unexpected write view: {name}")
    routed.add(name)
    return name + "_hot"


def promote(conn, name, predicate, params=None, *, prefix=""):
    """Caller-supplied predicates are trusted SQL over the frozen row aliased b."""
    # Keep even whole-series writes inside DuckDB and inside this transaction.
    # No Python list of historical rows or durable copy of a release is needed.
    conn.info.setdefault(_TOUCHED, set()).add(name)
    conn.execute(text(f"""
        CREATE TEMP TABLE _history_promote AS
        {prefix}
        SELECT b.* FROM {history.effective(name)} b
        ANTI JOIN {history.MASKS} m ON m.relation_name='{name}' AND m.id=b.id
        WHERE {predicate}
    """), params or {})
    conn.execute(text(f"INSERT INTO {name}_hot SELECT * FROM temp._history_promote"))
    conn.execute(text(f"""
        INSERT INTO {history.MASKS} SELECT '{name}', id FROM temp._history_promote
    """))
    if name == history.ADJUSTMENT:
        conn.execute(text(f"""
            DELETE FROM {history.LABELS} WHERE id IN (SELECT id FROM temp._history_promote)
        """))
    conn.execute(text("DROP TABLE temp._history_promote"))


def native_target(db, name, predicate, params=None, *, prefix=""):
    conn = db.connection()
    physical = target(conn, name)
    if physical != name:
        if name in history.RAW:
            raise ValueError("use ORM for raw corrections to preserve receipts")
        promote(conn, name, predicate, params, prefix=prefix)
    return physical


def _check_keys(conn, name):
    keys = ", ".join(f'"{k}"' for k in history.KEYS[name])
    missing = " OR ".join(f'"{k}" IS NULL' for k in history.KEYS[name])
    valid = conn.scalar(text(f"""
        SELECT count(*)=count(DISTINCT id) AND count(*)=count(DISTINCT ({keys}))
            AND count(*) FILTER (WHERE {missing})=0 FROM {name}
    """))
    if not valid:
        raise ValueError(f"missing or conflicting historical key: {name}")


def _discard_unchanged(conn, name):
    # Keep a release change even if a rebuild did not change the actual factor.
    labels = name == history.ADJUSTMENT
    match, extra = "h IS NOT DISTINCT FROM b", ""
    if labels:
        match = " AND ".join(
            f'h."{col}" IS NOT DISTINCT FROM b."{col}"'
            for col in (*history.KEYS[name], "factor", "quality_status", "created_at")
        )
        extra = """, h.release_id, h.updated_at,
            (h.updated_at IS DISTINCT FROM b.updated_at
              OR h.release_id IS DISTINCT FROM b.release_id) AS relabeled"""
    conn.execute(text(f"""
        CREATE TEMP TABLE _history_same AS
        SELECT h.id {extra} FROM {name}_hot h JOIN {history.base(name)} b USING(id)
        SEMI JOIN {history.MASKS} m ON m.relation_name='{name}' AND m.id=h.id
        WHERE {match}
    """))
    if labels:
        conn.execute(text(f"""
            INSERT INTO {history.LABELS}
            SELECT id, release_id, updated_at FROM temp._history_same WHERE relabeled
        """))
    same = "id IN (SELECT id FROM temp._history_same)"
    conn.execute(text(f"DELETE FROM {name}_hot WHERE {same}"))
    conn.execute(text(f"""
        DELETE FROM {history.MASKS} WHERE relation_name='{name}' AND {same}
    """))
    conn.execute(text("DROP TABLE temp._history_same"))


@event.listens_for(Engine, "commit")
def _finish(conn):
    """Prove logical key changes and discard identical promotions before commit."""
    if conn.dialect.name != "duckdb":
        return
    conn.info.pop(_PREPARED, None)
    conn.info.pop(_ROUTED, None)
    received = conn.info.pop(_RECEIVED, {})
    check = conn.info.pop(_CHECK, set())
    touched = conn.info.pop(_TOUCHED, set())
    try:
        for name in check:
            _check_keys(conn, name)
        for name in touched:
            _discard_unchanged(conn, name)
        for name, pending in received.items():
            if pending.batches or pending.ids:
                _reuse_observations(conn, name, pending)
    except Exception:
        # An event error aborts SQLAlchemy's commit before DBAPI.commit(). Do
        # not let a pooled connection retain an unfinished write transaction.
        conn.connection.rollback()
        raise


@event.listens_for(Engine, "rollback")
def _forget(conn):
    if conn.dialect.name == "duckdb" and not conn.invalidated:
        conn.info.pop(_PREPARED, None)
        conn.info.pop(_ROUTED, None)
        conn.info.pop(_RECEIVED, None)
        conn.info.pop(_TOUCHED, None)
        conn.info.pop(_CHECK, None)


def _bound(item, params):
    values = {}
    for col, value in item.items():
        if isinstance(value, BindParameter):
            value = params.get(value.key, value.value)
        if isinstance(value, ClauseElement):
            raise ValueError("expected bound values for history keys")
        values[getattr(col, "key", col)] = value
    return values


def _records(statement, many, one):
    if statement.select is not None:
        raise ValueError("use the scoped bulk writer for INSERT SELECT")
    if statement._multi_values:
        return [_bound(row, {}) for group in statement._multi_values for row in group]
    if statement._values:
        return [_bound(statement._values, params) | dict(params) for params in many or [one]]
    return list(many) or [one]


def _insert_scope(conn, statement, name, many, one):
    rows = _records(statement, many, one)
    conflict = getattr(statement, "_post_values_clause", None)
    changed = {getattr(k, "key", k) for k, _ in getattr(conflict, "update_values_to_set", ())}
    if name in history.RAW:
        if changed and any(row.get("id") is None for row in rows):
            # A generated ID could hit an explicitly numbered owner. Its
            # dependents must be isolated before any conflict update.
            raise ValueError("raw conflict updates require explicit IDs")
        # A fresh observation receives a new sequence ID. Distinct versions
        # and import batches can legitimately have the same business key.
        _pending(conn, name).batches.update(
            r["batch_id"] for r in rows if r.get("batch_id") is not None
        )
        rows = [row for row in rows if "id" in row]
        if not rows:
            return
        # Explicit IDs include INSERT ON CONFLICT. Resolve both the targeted
        # receipt and every receipt relying on a targeted body before the DML.
        _materialize_dependents(conn, name, {r["id"] for r in rows})
    keys = history.KEYS[name]
    if any("id" in row for row in rows) or changed.intersection(("id", *keys)):
        conn.info.setdefault(_CHECK, set()).add(name)
    defaults = {"version": "v1", "adjust_type": "none"}
    pending = [tuple(row.get(k, defaults.get(k)) for k in keys) for row in rows]
    if name == history.DAILY:
        resolved = conn.info.get(_PREPARED, ())
        pending = [row for row in pending if row not in resolved]
    _resolve_keys(conn, name, pending)


def prepare_bars(db, candidates):
    conn = db.connection()
    if target(conn, history.DAILY) == history.DAILY:
        return
    resolved = conn.info.setdefault(_PREPARED, set())
    keys = {(row.symbol, row.trade_date, row.adjust_type) for row in candidates} - resolved
    _resolve_keys(conn, history.DAILY, list(keys))
    resolved.update(keys)


def _resolve_keys(conn, name, pending):
    if not pending:
        return
    keys = history.KEYS[name]
    if any(None in row for row in pending):
        raise ValueError(f"missing control business key: {name}")
    if "trade_date" in keys:
        # Bounds belong to the sealed base, never to the changing logical table.
        # No historical row can collide with a new trading day outside them.
        bounds = conn.info.setdefault(_RANGES, {})
        if name not in bounds:
            bounds[name] = conn.execute(text(f"""
                SELECT min(trade_date), max(trade_date) FROM {history.base(name)}
            """)).one()
        low, high = bounds[name]
        i = keys.index("trade_date")
        pending = [r for r in pending if type(r[i]) is not date or (low and low <= r[i] <= high)]
        if not pending:
            return
    values, columns, filters = {}, [], []
    for i, key in enumerate(keys):
        items = [r[i] for r in pending]
        if len(set(items)) == 1:
            filters.append(f'b."{key}"=:key{i}')
            values[f"key{i}"] = items[0]
        else:
            values[f"key{i}"] = items
            columns.append(f'unnest(:key{i}) AS "{key}"')
    if columns:
        matches = " AND ".join(f'p."{k}"=b."{k}"' for i, k in enumerate(keys)
                               if isinstance(values[f"key{i}"], list))
        filters.append(f"EXISTS (SELECT 1 FROM (SELECT {','.join(columns)}) p WHERE {matches})")
    promote(conn, name, " AND ".join(filters), values)


def _update_scope(conn, statement, name, many, one):
    if statement.is_update:
        changed = {getattr(k, "key", k) for k in (statement._values or {})}
        for params in many or [one]:
            changed.update(params)
        if changed.intersection(("id", *history.KEYS[name])):
            conn.info.setdefault(_CHECK, set()).add(name)
    # Predicate semantics belong to the full logical view, including hot rows.
    ids = select(statement.table.c.id)
    if statement.whereclause is not None:
        ids = ids.where(statement.whereclause)
    matched = set()
    for params in many or [one]:
        matched.update(conn.execute(ids, params).scalars())
    if matched:
        if name in history.RAW:
            _materialize_dependents(conn, name, matched)
        promote(conn, name, "b.id IN (SELECT unnest(CAST(:ids AS BIGINT[])))",
                {"ids": list(matched)})


@lru_cache(maxsize=12)
def _hot(table):
    return table.to_metadata(MetaData(), name=table.name + "_hot")


@event.listens_for(Engine, "before_execute", retval=True)
def _route(conn, statement, many, one, options):
    if not getattr(statement, "is_dml", False) or conn.dialect.name != "duckdb":
        return statement, many, one
    table = statement.table
    name = getattr(table, "fullname", None)
    if name not in history.KEYS or target(conn, name) == name:
        return statement, many, one
    if name in history.RAW:
        _pending(conn, name)
    if statement.is_insert:
        _insert_scope(conn, statement, name, many, one)
    else:
        _update_scope(conn, statement, name, many, one)
        if statement._propagate_attrs.get("compile_state_plugin") == "orm":
            return statement.execution_options(stock_master_dml_target=name), many, one
    hot = _hot(table.metadata.tables[name])

    def replace(node):
        if getattr(node, "fullname", None) == name:
            return hot
        if hasattr(node, "key") and getattr(getattr(node, "table", None), "fullname", None) == name:
            return hot.c[node.key]
        return None

    routed = visitors.replacement_traverse(statement, {}, replace)
    conflict = getattr(routed, "_post_values_clause", None)
    where = getattr(conflict, "update_whereclause", None)
    if where is not None:
        # PostgreSQL-style ON CONFLICT keeps this condition off the normal
        # traversal. Map only target columns, never the excluded pseudo-table.
        conflict.update_whereclause = visitors.replacement_traverse(where, {}, replace)
    return routed, many, one


@event.listens_for(Engine, "before_cursor_execute", retval=True)
def _mapped_dml(conn, cursor, sql, params, context, executemany):
    # ORM bulk DML resolves the mapped table again inside its compiler. Keep
    # that compiler and its identity-map synchronization. Only change generated
    # DML against an allowlisted, already promoted table. Never process user SQL.
    if not context.compiled or not (context.isupdate or context.isdelete):
        return sql, params
    statement = context.compiled.statement
    name = statement.get_execution_options().get("stock_master_dml_target")
    if name is None:
        return sql, params
    if (name not in history.KEYS or statement.table.fullname != name
            or not (statement.is_update or statement.is_delete)):
        raise ValueError("unexpected mapped write")
    prefix = ("UPDATE " if statement.is_update else "DELETE FROM ") + name
    if not sql.startswith(prefix + " "):
        raise ValueError("unexpected mapped write format")
    # DuckDB token positions are UTF-8 byte offsets. A literal, comment or
    # differently qualified name must never be rewritten as a table reference.
    data = sql.encode()
    qualified = (name + ".").encode()
    cuts = [len(prefix)]
    for pos, kind in duckdb.tokenize(sql):
        if kind.name == "identifier" and data.startswith(qualified, pos):
            cuts.append(pos + len(name))
        if kind.name == "keyword" and data[pos:pos + 6].upper() == b"SELECT":
            raise ValueError("use a scoped native write for a subquery")
    for end in reversed(cuts):
        data = data[:end] + b"_hot" + data[end:]
    return data.decode(), params


@dataclass
class _RawChanges:
    batches: set[int] = field(default_factory=set)
    ids: set[int] = field(default_factory=set)


def _pending(conn, name) -> _RawChanges:
    received = conn.info.setdefault(_RECEIVED, {})
    if name not in received:
        # Readers remain concurrent. A second writer on a stale snapshot must
        # conflict even when one only inserts a receipt and the other deletes
        # the owner, which would otherwise touch different physical tables.
        conn.execute(text(f"""
            UPDATE {raw_history.WRITERS} SET epoch=epoch+1
            WHERE relation_name=:name RETURNING epoch
        """), {"name": name}).one()
        received[name] = _RawChanges()
    return received[name]


def _reuse_observations(conn, name, pending):
    """Only fold exact repeats in this import. Keep every receipt directly resolvable."""
    columns = list(conn.execute(text(f"SELECT * FROM {name}_hot WHERE false")).keys())
    candidates = f"""
        SELECT a.* FROM {name}_hot a
        ANTI JOIN {raw_history.RECEIPTS} r ON r.relation_name='{name}' AND r.owner_id=a.id
        WHERE a.batch_id IN (SELECT unnest(CAST(:batches AS BIGINT[])))
           OR a.id IN (SELECT unnest(CAST(:ids AS BIGINT[])))
    """
    # An explicit ID need not advance DuckDB's sequence. A future generated
    # ID must conflict with a receipt just like a physical primary key.
    if conn.scalar(text(f"""
        SELECT true FROM {name}_hot a JOIN {raw_history.RECEIPTS} r
          ON r.relation_name='{name}' AND r.id=a.id LIMIT 1
    """)):
        raise ValueError(f"conflicting historical receipt: {name}")
    query = raw_history.repeated(name, columns, candidates, history.physical(name))
    params = {"batches": list(pending.batches), "ids": list(pending.ids)}
    folded = conn.execute(text(query + " RETURNING id"), params).scalars().all()
    if folded:
        conn.execute(text(f"""
            DELETE FROM {name}_hot WHERE id IN (SELECT unnest(CAST(:ids AS BIGINT[])))
        """), {"ids": folded})


def _materialize_dependents(conn, name, ids):
    # An explicit correction of the owner must not change an earlier or later
    # observation. Detach only the affected receipts before modifying either.
    selected = "SELECT unnest(CAST(:ids AS BIGINT[]))"
    pending = _pending(conn, name)
    pending.ids.update(ids)
    rows = conn.execute(text(f"""
        SELECT id FROM {raw_history.RECEIPTS} WHERE relation_name='{name}'
            AND (id IN ({selected}) OR owner_id IN ({selected}))
    """), {"ids": list(ids)}).all()
    if not rows:
        return
    pending.ids.update(r.id for r in rows)
    params = {"ids": [r.id for r in rows]}
    conn.execute(text(f"""
        INSERT INTO {name}_hot SELECT * FROM {name} WHERE id IN ({selected})
    """), params)
    conn.execute(text(f"""
        DELETE FROM {raw_history.RECEIPTS} WHERE relation_name='{name}' AND id IN ({selected})
    """), params)
