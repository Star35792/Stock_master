"""Install and prove control-plane memberships, raw evidence and residuals."""

import re

from app.database import market_history as history, raw_history
from scripts.maintenance import evidence_parts, parquet_control_plane
from scripts.maintenance.verify_vault import compare


def _unique_keys(c, catalog, name):
    params = [catalog, *name.split(".")]
    constraints = c.execute("""
        SELECT constraint_column_names FROM duckdb_constraints()
        WHERE database_name=? AND schema_name=? AND table_name=?
          AND constraint_type IN ('PRIMARY KEY', 'UNIQUE')
    """, params).fetchall()
    result = {tuple(cols) for cols, in constraints}
    for ddl, in c.execute("""
        SELECT sql FROM duckdb_indexes()
        WHERE database_name=? AND schema_name=? AND table_name=? AND is_unique
    """, params).fetchall():
        match = re.fullmatch(r'[^()]+\(([\w," ]+)\);?', ddl)
        if match:
            result.add(tuple(part.strip().strip('"') for part in match[1].split(",")))
    return result


def _check_writer(c, catalog, name):
    hot = name + "_hot"
    keys = _unique_keys(c, catalog, hot)
    if ("id",) not in keys or history.KEYS[name] not in keys:
        raise ValueError(f"missing unique key on {hot}")
    value = c.execute("""
        SELECT column_default FROM duckdb_columns()
        WHERE database_name=? AND schema_name=? AND table_name=? AND column_name='id'
    """, [catalog, *hot.split(".")]).fetchone()
    seq = name.replace(".", "_") + "_id_seq"
    if value != (f"nextval('{seq}')",):
        raise ValueError(f"unexpected sequence default for {hot}")


def _id_index(name):
    return "uq_history_" + name.replace(".", "_") + "_id"


def install(c, statements):
    if set(statements) != {*history.KEYS, *map(history.base, history.KEYS)}:
        raise ValueError("incomplete control queries")
    c.execute(f"""
        CREATE SCHEMA control_history;
        CREATE TABLE {history.MASKS} (
            relation_name VARCHAR NOT NULL, id BIGINT NOT NULL, PRIMARY KEY(relation_name,id)
        );
        CREATE TABLE {history.LABELS} (
            id BIGINT PRIMARY KEY, release_id VARCHAR, updated_at TIMESTAMPTZ
        );
        CREATE TABLE {raw_history.WRITERS} (
            relation_name VARCHAR PRIMARY KEY, epoch BIGINT NOT NULL
        );
        INSERT INTO {raw_history.WRITERS} VALUES
            ('raw.daily_bar', 0), ('raw.financial_payload', 0);
        CREATE TABLE {raw_history.RECEIPTS} (
            relation_name VARCHAR NOT NULL CHECK (
                relation_name IN ('raw.daily_bar', 'raw.financial_payload')
            ),
            id BIGINT NOT NULL, owner_id BIGINT NOT NULL, batch_id BIGINT NOT NULL,
            imported_at TIMESTAMPTZ, CHECK (owner_id<id), PRIMARY KEY(relation_name,id)
        )
    """)
    for name in history.KEYS:
        if c.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone():
            raise ValueError("expected empty candidate")
        parquet_control_plane._rename(c, name, name + "_hot")
        catalog = c.execute("SELECT current_database()").fetchone()[0]
        if ("id",) not in _unique_keys(c, catalog, name + "_hot"):
            c.execute(f"CREATE UNIQUE INDEX {_id_index(name)} ON {name}_hot(id)")
        _check_writer(c, catalog, name)
        cold = history.base(name)
        c.execute(f"CREATE VIEW {cold} AS {statements[cold]}")
        c.execute(f"CREATE VIEW {name} AS {statements[name]}")


def copy_residual(c):
    # Only raw observations outside the four adopted filesets remain local.
    # The subsequent whole-table comparison rejects any ambiguous ID mapping.
    for name in sorted(history.RAW):
        candidate = f"SELECT s.* FROM src.{name} s ANTI JOIN {history.base(name)} b USING(id)"
        columns = [row[0] for row in c.execute(f"SELECT * FROM src.{name} LIMIT 0").description]
        c.execute(raw_history.repeated(name, columns, candidate, f"SELECT * FROM src.{name}"))
        c.execute(f"""
            INSERT INTO {name}_hot BY NAME
            SELECT t.* FROM ({candidate}) t ANTI JOIN {raw_history.RECEIPTS} r
              ON r.relation_name='{name}' AND r.id=t.id
        """)


def verify(c):
    before, after = (evidence_parts._inventory(c, db) for db in ("src", "dst"))
    for table in (history.MASKS, history.LABELS):
        if c.execute(f"SELECT 1 FROM dst.{table} LIMIT 1").fetchone():
            raise ValueError(f"unexpected control changes {table}")
        after["tables"].pop(table)
    after["tables"].pop(raw_history.WRITERS)
    writers = dict(c.execute(f"SELECT * FROM dst.{raw_history.WRITERS}").fetchall())
    if writers != dict.fromkeys(history.RAW, 0):
        raise ValueError("uninitialized raw write guards")
    after["tables"].pop(raw_history.RECEIPTS)
    receipts = dict(c.execute(f"""
        SELECT relation_name, count(*) FROM dst.{raw_history.RECEIPTS} GROUP BY relation_name
    """).fetchall())
    counts, residual = {}, {}
    for name, keys in history.KEYS.items():
        cold = history.base(name)
        hot = name + "_hot"
        for view in (cold, name):
            after["views"].pop(view)
        old = before["tables"].pop(name)
        current = after["tables"].pop(hot)
        n = c.execute(f"SELECT count(*) FROM dst.{hot}").fetchone()[0]
        if current != old.replace(name + "(", hot + "(") or (n and name not in history.RAW):
            raise ValueError(f"changed write schema or membership {name}")
        if name in history.RAW:
            residual[name] = n
            if c.execute(f"""
                WITH bodies AS (SELECT id FROM dst.{cold} UNION ALL SELECT id FROM dst.{hot})
                SELECT 1 FROM dst.{raw_history.RECEIPTS} r
                LEFT JOIN bodies owner ON owner.id=r.owner_id
                LEFT JOIN bodies duplicate ON duplicate.id=r.id
                WHERE r.relation_name='{name}' AND (owner.id IS NULL OR duplicate.id IS NOT NULL)
                LIMIT 1
            """).fetchone():
                raise ValueError(f"invalid raw receipt {name}")
        _check_writer(c, "dst", name)
        if ("id",) not in _unique_keys(c, "src", name):
            after["indexes"].pop(name.split(".")[0] + "." + _id_index(name))
        for index, sql in after["indexes"].items():
            after["indexes"][index] = sql.replace(hot + "(", name + "(")
        left, right = f"src.{name}", f"dst.{name}"
        shapes = [[(x[0], x[1]) for x in c.execute(
            f"SELECT * FROM {t} LIMIT 0"
        ).description] for t in (left, right, "dst." + hot)]
        if not shapes[0] == shapes[1] == shapes[2]:
            raise ValueError(f"changed columns {name}")
        keys_sql = ", ".join(f'"{k}"' for k in keys)
        missing = " OR ".join(f'"{k}" IS NULL' for k in keys)
        data = c.execute(f"""
            SELECT count(*), count(DISTINCT id), max(id),
                   count(DISTINCT ({keys_sql})), count(*) FILTER (WHERE {missing})
            FROM {left}
        """).fetchone()
        if data[0] != data[1] or data[0] != data[3] or data[4]:
            raise ValueError(f"missing or repeated identifiers {name}")
        seq = name.replace(".", "_") + "_id_seq"
        start = c.execute("""
            SELECT start_value FROM duckdb_sequences()
            WHERE database_name='dst' AND sequence_name=? AND increment_by=1
        """, [seq]).fetchone()
        if not start or (data[0] and start[0] <= data[2]):
            raise ValueError(f"invalid sequence for {name}")
        counts[name] = compare(c, name, left, right)
        if name in history.RAW:
            if not 0 < residual[name] < counts[name] or c.execute(f"""
                SELECT 1 FROM {left} a JOIN {right} b USING(id)
                WHERE encode(a.raw_payload::VARCHAR) IS DISTINCT FROM encode(b.raw_payload::VARCHAR)
                LIMIT 1
            """).fetchone():
                raise ValueError(f"changed raw bytes or missing membership {name}")
        print(name, counts[name], flush=True)
    return dict(unchanged=evidence_parts.compare_catalogs(c, before, after),
                rows=counts, residual=residual, receipts=receipts, ties=check_order(c))


def check_order(c):
    """Protect existing last-observation readers without inventing a source priority."""
    old, new = (f"{db}.{history.VALUATION}" for db in ("src", "dst"))
    if c.execute(f"""
        SELECT 1 FROM (SELECT id FROM {old}) a POSITIONAL JOIN
            (SELECT id FROM {new}) b WHERE a.id IS DISTINCT FROM b.id LIMIT 1
    """).fetchone():
        raise ValueError("changed valuation order")
    tied = c.execute(f"""
        SELECT trade_date, count(*) FROM (
            SELECT symbol,trade_date FROM {old}
            WHERE json_extract_string(raw_payload,'$._research_batch_id') IS NULL
            GROUP BY ALL HAVING count(*)>1
        ) t GROUP BY trade_date ORDER BY trade_date
    """).fetchall()
    for day in [None, *(d for d, _ in tied)]:
        where = "true" if day is None else f"trade_date=DATE '{day.isoformat()}'"
        if c.execute(f"""
            SELECT 1 FROM (SELECT * FROM {old} WHERE {where} ORDER BY symbol,trade_date) a
            POSITIONAL JOIN (SELECT * FROM {new} WHERE {where} ORDER BY symbol,trade_date) b
            WHERE a.id IS DISTINCT FROM b.id LIMIT 1
        """).fetchone():
            raise ValueError("changed tied valuation source")
    count, diff = c.execute(f"""
        SELECT count(*),count(*) FILTER (WHERE n>1) FROM (
            SELECT symbol,report_date,period_end,statement_type,
                   count(DISTINCT struct_pack(metrics:=metrics::VARCHAR)) n
            FROM dst.{history.STATEMENT} GROUP BY ALL HAVING count(*)>1
        )
    """).fetchone()
    if diff:
        raise ValueError("ambiguous statement metrics")
    return dict(valuation={str(d): n for d, n in tied}, statements=count)
