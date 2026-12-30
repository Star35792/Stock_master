"""Transactional content addressing for the control-plane JSON columns.

Public names remain readable by native DuckDB clients. Only the DML generated
for these two mapped tables is routed, never a text substitution in user SQL.
"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from sqlalchemy import BigInteger, MetaData, Table, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql import visitors

from app.database import evidence_parts as parts

FIELDS = {"raw.vendor_snapshot": "raw_payload", "factor.factor_run": "metadata"}
BODY = "metadata.json_body"
HISTORY = "metadata.json_body_history"
SEQUENCE = "json_body_id_seq"


def hydrated(alias: str) -> str:
    prefix = alias + "." if alias else ""
    return f"""CASE WHEN {prefix}pdf IS NULL THEN {prefix}body
                ELSE CAST('{{"pdf_base64": "' || to_base64({prefix}pdf) || '"}}' AS JSON) END"""


def view_sql(name: str, *, evidence=False, unified=False) -> str:
    if evidence and name == "raw.vendor_snapshot":
        return parts.raw_view(hydrated("b"), unified=unified)
    fields = [FIELDS[name]]
    if name == "factor.factor_run":
        fields.append("parameters")
    replacements, joins = [], []
    for field in fields:
        alias = "b_" + field
        replacements.append(f"""
            CASE WHEN r.{field} IS NOT NULL AND {alias}.id IS NULL
                 THEN error('missing JSON body') ELSE {hydrated(alias)} END AS {field}""")
        # A factor run rarely refers to a sealed raw capture. Restrict that
        # branch before either large dictionary can become a join build side.
        used = ""
        if name == "factor.factor_run":
            used = (f" SEMI JOIN (SELECT DISTINCT {field} id FROM {name}_refs "
                    f"WHERE {field} < 0) used USING (id)")
        extra, hot, sealed = "", "", ""
        if evidence:
            hot = " AND NOT is_part"
            sealed = " WHERE NOT is_part"
            ids = f"SELECT {field} FROM {name}_refs WHERE {field} IS NOT NULL"
            reconstructed = parts.body_sql(ids_sql=ids)
            extra = f" UNION ALL SELECT id, body, NULL AS pdf FROM ({reconstructed})"
        joins.append(f"""
            LEFT JOIN (
                SELECT id, body, pdf FROM {BODY} WHERE id > 0{hot}
                UNION ALL SELECT id, body, pdf FROM {HISTORY}{used}{sealed}{extra}
            ) {alias} ON r.{field}={alias}.id""")
    return f"""
        CREATE VIEW {name} AS
        SELECT r.* REPLACE ({",".join(replacements)})
        FROM {name}_refs r {" ".join(joins)}
    """


def create_layout(run, *, restore=False, restore_originals=False):
    """Transform two EMPTY tables in the current catalog, before loading any data."""
    if not restore:
        run(f"CREATE SEQUENCE {SEQUENCE}")
        run(f"""
            CREATE TABLE {BODY} (
                id BIGINT PRIMARY KEY DEFAULT nextval('{SEQUENCE}'),
                digest VARCHAR UNIQUE NOT NULL,
                body JSON, pdf BLOB,
                CHECK ((id < 0 AND body IS NULL AND pdf IS NULL) OR
                       (id > 0 AND ((body IS NULL) <> (pdf IS NULL)) AND
                        sha256(({hydrated("")})::VARCHAR) = digest))
            )
        """)
        # Never rewrite sealed captures on a checkpoint of new evidence.
        run(f"""CREATE TABLE {HISTORY} (
            id BIGINT PRIMARY KEY CHECK (id<0), body JSON, pdf BLOB,
            CHECK ((body IS NULL) <> (pdf IS NULL))
        )""")
    for name, column in FIELDS.items():
        source, target = name, name + "_refs"
        old, new = "JSON", "BIGINT"
        if restore:
            source, target = target, source
            old, new = new, old
            run(f"DROP VIEW {name}")
        if run(f"SELECT 1 FROM {source} LIMIT 1").fetchone():
            raise ValueError(f"expected empty table: {source}")
        match = (
            "WHERE database_name=current_database() "
            f"AND schema_name || '.' || table_name='{source}'"
        )
        ddl = run("SELECT sql FROM duckdb_tables() " + match).fetchone()[0]
        indexes = run("SELECT sql FROM duckdb_indexes() " + match).fetchall()
        if ddl.count(f"{column} {old}") != 1 or f"{source}(" not in ddl:
            raise ValueError(f"unsupported schema: {source}")
        if name == "factor.factor_run":
            ddl = ddl.replace(f"parameters {old}", f"parameters {new}")
        run(f"DROP TABLE {source}")
        run(ddl.replace(f"{source}(", f"{target}(").replace(f"{column} {old}", f"{column} {new}"))
        for (sql,) in indexes:
            run(sql.replace(f"{source}(", f"{target}("))
        if not restore:
            run(view_sql(name))
    if restore:
        if not restore_originals:
            run(f"DROP TABLE {HISTORY}")
            run(f"DROP TABLE {BODY}")
            run(f"DROP SEQUENCE {SEQUENCE}")


def physical_name(conn: Connection, name: str) -> str:
    if name not in FIELDS:
        raise ValueError(name)
    if conn.dialect.name != "duckdb":
        return name
    sql = conn.scalar(
        text(
            "SELECT sql FROM duckdb_views() WHERE database_name=current_database() "
            "AND schema_name || '.' || view_name=:name"
        ),
        {"name": name},
    )
    if sql is None:
        return name
    if ("metadata.original_payload" in sql and name == "raw.vendor_snapshot"
            and name + "_refs" in sql):
        from app.database import originals

        if originals.enabled(conn):
            return name + "_refs"
    if name + "_refs" not in sql or HISTORY not in sql or BODY + " " not in sql:
        raise ValueError(f"unexpected JSON view: {name}")
    return name + "_refs"


def binary_layout(conn: Connection) -> bool:
    return bool(conn.scalar(text(
        "SELECT count(*) FROM duckdb_columns() WHERE database_name=current_database() "
        "AND schema_name='metadata' AND table_name='json_body' AND column_name='pdf'"
    )))


def pdf_bytes(raw: str) -> bytes | None:
    """Only the losslessly reversible one-field envelope, never nested evidence."""
    prefix = '{"pdf_base64": "'
    if not raw.startswith(prefix + "JVBER") or not raw.endswith('"}'):
        return None
    encoded = raw[len(prefix):-2]
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if data.startswith(b"%PDF-") and base64.b64encode(data).decode("ascii") == encoded:
        return data
    return None


def intern(conn: Connection, raw: str | None, binary: bool | None = None,
           *, parameter: bool = False) -> int | None:
    """Use the original JSON text. SQL NULL has no body, JSON null has one."""
    if raw is None:
        return None
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if binary is None:
        binary = binary_layout(conn)
    evidence = binary and parts.enabled(conn)
    if evidence:
        from app.database import originals

        if originals.enabled(conn):
            return originals.intern(conn, raw, key, parameter=parameter)
        existing = conn.execute(text(f"""
            SELECT id FROM {BODY} WHERE digest=:key
            AND id IN (SELECT owner_id FROM metadata.evidence_parts)
        """), {"key": key}).scalar_one_or_none()
        if existing is not None:
            if parts.read(conn, existing) != raw:
                raise ValueError("evidence digest collision or damaged content")
            return existing
    expr = hydrated("j") if binary else "body"
    row = conn.execute(
        text(f"SELECT id, ({expr})::VARCHAR = :raw FROM {BODY} j WHERE digest=:key"),
        {"raw": raw, "key": key},
    ).first()
    if row is not None:
        same = row[1]
        if row[0] < 0:
            same = conn.scalar(
                text(f"SELECT ({expr})::VARCHAR = :raw FROM {HISTORY} j WHERE id=:id"),
                {"id": row[0], "raw": raw},
            )
        if not same:
            raise ValueError("JSON body digest collision or damaged content")
        return row[0]
    if binary and (pdf := pdf_bytes(raw)) is not None:
        return conn.scalar(
            text(f"INSERT INTO {BODY}(digest,pdf) VALUES (:key,:pdf) RETURNING id"),
            {"key": key, "pdf": pdf},
        )
    if evidence and (part_id := parts.store(conn, raw, key)) is not None:
        return part_id
    return conn.scalar(
        text(f"INSERT INTO {BODY}(digest, body) VALUES (:key, CAST(:raw AS JSON)) RETURNING id"),
        {"raw": raw, "key": key},
    )


@lru_cache(maxsize=4)
def _references(table: Table, binary: bool = False) -> Table:
    refs = table.to_metadata(MetaData(), name=table.name + "_refs")
    refs.c[FIELDS[table.fullname]].type = BigInteger()
    if binary and table.fullname == "factor.factor_run":
        refs.c.parameters.type = BigInteger()
        refs.c.parameters.default = None
    return refs


@event.listens_for(Session, "do_orm_execute")
def _bulk_delete(state):
    """Route explicit ORM deletes before the mapper resolves its logical table."""
    if not state.is_delete or not state.is_orm_statement:
        return
    statement = state.statement
    table = statement.table
    name = getattr(table, "fullname", None)
    if name not in FIELDS or physical_name(state.session.connection(), name) == name:
        return
    if statement._returning:
        raise ValueError("use ORM flush for JSON deletes with returned values")
    refs = _references(table.metadata.tables[name])
    routed = refs.delete()
    if statement.whereclause is not None:
        # Evaluate predicates on the original JSON view, never on an integer reference.
        ids = table.select().with_only_columns(table.c.id).where(statement.whereclause)
        routed = routed.where(refs.c.id.in_(ids))
    return state.invoke_statement(statement=routed)


@event.listens_for(Engine, "before_execute", retval=True)
def _route_writes(conn, statement, many, one, options):
    if not getattr(statement, "is_dml", False) or conn.dialect.name != "duckdb":
        return statement, many, one
    table = statement.table
    name = getattr(table, "fullname", None)
    if name not in FIELDS or physical_name(conn, name) == name:
        return statement, many, one

    if (
        (not statement.is_delete and not (many or one))
        or getattr(statement, "_values", None)
        or statement._returning
    ):
        raise ValueError("use ORM flush with bound parameters for JSON references")
    # ORM bulk statements can carry an annotated copy with indexes bound to
    # the original Table. Clone the registered table, not the annotations.
    binary = binary_layout(conn)
    refs = _references(table.metadata.tables[name], binary)
    fields = [FIELDS[name]]
    if binary and name == "factor.factor_run":
        fields.append("parameters")

    def parameters(values):
        if not values:
            return values
        result = dict(values)
        for field in fields:
            if field not in values and not (statement.is_insert and field == "parameters"):
                continue
            encode = table.c[field].type.dialect_impl(conn.dialect).bind_processor(conn.dialect)
            result[field] = intern(
                conn, encode(values.get(field, {})), binary, parameter=name == "factor.factor_run"
            )
        return result

    def replace(node):
        if node is table:
            return refs
        if getattr(getattr(node, "table", None), "fullname", None) == name and hasattr(
            node, "key"
        ):
            if node.key in fields:
                raise ValueError("use a primary key predicate for JSON writes")
            return refs.c[node.key]
        return None

    routed = visitors.replacement_traverse(statement, {}, replace)
    return routed, [parameters(p) for p in many], parameters(one)
