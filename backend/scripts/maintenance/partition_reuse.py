"""Share only identical immutable warm partitions, with all original paths intact."""

import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _safe(path: Path, root: Path):
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise ValueError(f"redirected partition: {path}")


def candidates(root, *, only=None, exclude=()):
    root = root.absolute()
    groups = defaultdict(list)
    for manifest in sorted(root.glob("*/" + (only or "*/*") + "/manifest.json")):
        folder = manifest.parent
        if folder.relative_to(root).as_posix() in exclude:
            continue
        summary = folder.parents[1] / "export_summary.json"
        if not summary.exists() or not json.loads(summary.read_bytes()).get("all_ok"):
            continue
        _safe(manifest, root)
        _safe(summary, root)
        entries = {}
        for item in json.loads(manifest.read_bytes())["files"]:
            name = "/".join(item["path"].replace(chr(92), "/").split("/")[3:])
            entries[name] = item["size"], item["sha256"]
        for path in sorted(folder.rglob("*.parquet")):
            name = path.relative_to(folder).as_posix()
            if name not in entries:
                continue
            size, sha = entries[name]
            if path.stat().st_size == size:
                groups[(path.relative_to(root).parts[1:], size, sha)].append(path)
    return groups


def identical(root, exclude):
    for (_, size, sha), paths in candidates(root, exclude=exclude).items():
        if len(paths) < 2:
            continue
        for path in paths:
            _safe(path, root)
            if path.stat().st_nlink != 1 or _sha(path) != sha:
                raise ValueError(f"changed or linked partition: {path}")
        for path in paths[1:]:
            yield paths[0], path, size, sha


def reuse_export(root, folder, entries):
    """Called on fresh output before manifest publication. Never replace a published file."""
    folder, root = folder.absolute(), root.absolute()
    if (folder / "manifest.json").exists() or (folder.parents[1] / "export_summary.json").exists():
        raise FileExistsError("release already published")
    only = "/".join(folder.parts[-2:])
    groups = candidates(root, only=only)
    for entry in entries:
        path = root / entry["path"]
        _safe(path, folder)
        match = groups.get((path.relative_to(root).parts[1:], entry["size"], entry["sha256"]))
        if not match:
            continue
        source = match[0]
        _safe(source, root)
        if (_sha(source) != entry["sha256"] or _sha(path) != entry["sha256"]
                or path.stat().st_nlink != 1):
            raise ValueError("immutable partition changed during export")
        tmp = path.with_suffix(".reuse")
        tmp.hardlink_to(source)
        try:
            os.replace(tmp, path)
            entry["shared_with"] = source.relative_to(root).as_posix()
        finally:
            tmp.unlink(missing_ok=True)


def _frozen_factors(con, folders, keys):
    """Prove the first parent and the immutable part of the control view are one scan.

    An unrecognized plan or any overlap must use the ordinary row comparison.
    """
    from app.database import lake_binding as lake

    if not (data := lake.binding(folders[0], lake.FACTOR)):
        return None
    sql = dict(con.execute("""
        SELECT schema_name||'.'||view_name, sql FROM duckdb_views()
        WHERE database_name=current_database() AND (schema_name,view_name) IN
            (('factor','factor_value'),('control_archive','visible_factor'))
    """).fetchall())
    control = "control_archive.visible_factor"
    hot = "factor.factor_value_hot"
    expected = {control: lake.control_views(data)[control], lake.FACTOR:
                f"SELECT * FROM {hot} UNION ALL BY NAME SELECT * FROM {control}"}
    if sql.keys() != expected.keys():
        return None
    # DuckDB renders the DATE type differently when reopening a persisted view.
    for name, query in expected.items():
        con.execute(f"CREATE OR REPLACE TEMP VIEW warm_plan AS {query}")
        planned = con.execute("""
            SELECT sql FROM duckdb_views() WHERE temporary AND view_name='warm_plan'
        """).fetchone()[0]
        con.execute("DROP VIEW temp.main.warm_plan")
        if (sql[name].partition(" AS ")[2]
                != planned.partition(" AS ")[2].replace(' AS "DATE"', ' AS DATE')):
            return None
    if con.execute(f"SELECT 1 FROM {hot} LIMIT 1").fetchone() and con.execute(
        f"SELECT 1 FROM {hot} JOIN {control} USING ({','.join(keys)}) LIMIT 1"
    ).fetchone():
        return None
    return hot, con.execute(f"SELECT count(*) FROM {control}").fetchone()[0]


def _match(shape, prior, computed):
    # An unnumbered factor recomputation generates fresh maintenance clocks.
    # Its retry inherits the original clocks only for the identical version and
    # value, never for a numbered run, a correction or a different factor type.
    extra = []
    compare = list(shape)
    if computed:
        prior = prior.copy()
        if "id" in prior and "id" not in shape:
            prior.pop("id")
            extra.append("p.id IS NULL")
        if ({"created_at", "updated_at", "run_id", "value"} <= shape.keys()
                and shape == prior):
            compare = [k for k in shape if k not in ("updated_at", "created_at")]
            extra.extend(["p.run_id IS NULL", "t.run_id IS NULL",
                          "p.created_at=p.updated_at", "t.created_at=t.updated_at"])
    if shape != prior:
        return "false"
    for col in compare:
        lhs, rhs = f't."{col}"', f'p."{col}"'
        if str(shape[col]) == "JSON":
            lhs, rhs = f"encode({lhs}::VARCHAR)", f"encode({rhs}::VARCHAR)"
        extra.append(f"{lhs} IS NOT DISTINCT FROM {rhs}")
    return " AND ".join(extra)


def _windows(con, shape, source, keys):
    """Partition only on an actual key. A changed observation date cannot hide an ID."""
    if "trade_date" in keys and str(shape["trade_date"]) == "DATE":
        key, group = "trade_date", "date_trunc('month', trade_date)"
    elif "id" in keys and str(shape["id"]) in ("BIGINT", "INTEGER"):
        key, group = "id", "id // 120000"
    else:
        return ["true"]
    rows = con.execute(f"""
        SELECT min({key}),max({key}),count(*) FROM {source}
        WHERE {key} IS NOT NULL GROUP BY {group} ORDER BY 1
    """).fetchall()
    if not rows:
        return []
    limits = []
    first, last, count = rows[0]
    for lo, hi, size in rows[1:]:
        if count + size > 180_000:
            limits.append((first, last))
            first, count = lo, 0
        last, count = hi, count + size
    limits.append((first, last))
    return [f"{key} BETWEEN '{lo}' AND '{hi}'" for lo, hi in limits]


def delta_source(con, store, parent, schema, table, *, computed=False):
    """Compare each source key only with its newest visible parent observation.

    Never suppress a correction that happens to match a superseded ancestor.
    Missing or duplicate identities are not proof of equivalence.
    """
    from app.database import incremental_members as members, parquet_registry
    from app.database.lake_binding import FACTOR, layer_scan
    from app.repositories.warm_layer import WARM_TABLE_KEYS
    from app.repositories.warm_verification import verified_layers

    source = f"{schema}.{table}"
    if computed and source != FACTOR:
        raise ValueError("only generated factors have maintenance clocks")
    keys = WARM_TABLE_KEYS[schema, table]
    folders = verified_layers(con, store, parent, schema, table)

    def columns(relation):
        return {col[0]: col[1] for col in con.execute(
            f"SELECT * FROM {relation} LIMIT 0"
        ).description if col[0] not in ("trade_year", "trade_month")}

    shape = columns(source)
    if not folders or not set(keys) <= shape.keys():
        return source, 0
    if not all(col.isidentifier() for col in shape):
        raise ValueError("unexpected source column")
    frozen = 0
    if source == FACTOR and not computed and (base := _frozen_factors(con, folders, keys)):
        source, frozen = base
    total = con.execute(f"SELECT count(*) FROM {source}").fetchone()[0]
    if not total:
        return source, frozen
    key_list = ",".join(keys)
    lhs = ",".join(f't."{k}"' for k in keys)
    seen = "temp.main.warm_seen"
    con.execute(f"DROP TABLE IF EXISTS {seen}")
    con.execute(f"""
        CREATE TEMP TABLE warm_seen AS
        SELECT {key_list}, false AS identical, NULL::VARCHAR AS owner FROM {source} WHERE false
    """)
    layers = []
    for folder in folders:
        scan = layer_scan(folder)
        prior = columns(scan)
        owner = "NULL"
        if (source == members.VALUATION and "observed_at" in shape and shape == prior
                and parquet_registry.receipt(store.warm_root.parent)):
            body = {k: t for k, t in shape.items() if k != "observed_at"}
            same = _match(body, body, False)
            scan = members.valuation_owner_scan(folder)
            owner = (f"CASE WHEN count(*)=1 AND bool_and({same}) "
                     f"THEN min(p.{members.DONOR}) END")
        layers.append((scan, _match(shape, prior, computed), owner))
    for scope in _windows(con, shape, source, keys):
        # A wide raw or daily-bar join can otherwise build a hash table for years
        # of unrelated history. Materialize just this key range inside the session.
        con.execute("DROP TABLE IF EXISTS temp.main.warm_batch")
        con.execute(f"CREATE TEMP TABLE warm_batch AS SELECT * FROM {source} WHERE {scope}")
        for scan, match, owner in layers:
            con.execute(f"""
                INSERT INTO {seen}
                SELECT {lhs}, count(*)=1 AND bool_and({match}), {owner}
                FROM (SELECT * FROM {scan} WHERE {scope}) p
                JOIN (SELECT * FROM temp.main.warm_batch ANTI JOIN
                      (SELECT * FROM {seen} WHERE {scope}) USING ({key_list})) t
                    USING ({key_list})
                GROUP BY {lhs}
            """)
            if not con.execute(f"""
                SELECT 1 FROM temp.main.warm_batch ANTI JOIN
                    (SELECT * FROM {seen} WHERE {scope}) USING ({key_list}) LIMIT 1
            """).fetchone():
                break
        con.execute("DROP TABLE temp.main.warm_batch")
    inherited = con.execute(f"SELECT count(*) FROM {seen} WHERE identical").fetchone()[0]
    remaining = f"""(SELECT * FROM {source} ANTI JOIN
        (SELECT {key_list} FROM {seen} WHERE identical) old USING ({key_list}))"""
    return remaining, inherited + frozen


def _valuation_references(con, source, columns):
    from app.database import incremental_members as members, parquet_registry

    donors = con.execute("""
        SELECT owner, count(*) FROM temp.main.warm_seen
        WHERE NOT identical AND owner IS NOT NULL GROUP BY owner ORDER BY owner
    """).fetchall()
    if not donors:
        return source, None
    keep = {"symbol", "trade_date", "observed_at"}
    values = ", ".join(
        f't."{col}"' if col in keep else
        f'CASE WHEN r.owner IS NULL THEN t."{col}" END AS "{col}"'
        for col in columns
    )
    query = f"""(SELECT {values}, r.owner AS {members.DONOR}
        FROM {source} t LEFT JOIN temp.main.warm_seen r USING(symbol,trade_date))"""
    return query, dict(version=1, base=parquet_registry.READY, name=members.VALUATION,
                       rows=sum(n for _, n in donors), donors=[tag for tag, _ in donors])


def reference_rows(con, data, name, source, date_column):
    """Store only sealed row membership when the exact body is already available."""
    from app.database import incremental_members as members, market_history as history, raw_history

    if name == members.VALUATION and source != name:
        columns = [r[0] for r in con.execute(f"SELECT * FROM {source} LIMIT 0").description]
        return _valuation_references(con, source, columns)
    if name not in members.SUPPORTED or not (data / history.ROOT / "READY.json").is_file():
        return source, None
    owner = members.basis(data, name)

    def shape(scan):
        return {r[0]: str(r[1]) for r in con.execute(f"SELECT * FROM {scan} LIMIT 0").description}

    columns = shape(source)
    if (columns != shape(owner) or "id" not in columns or members.COLUMN in columns
            or any(not col.isidentifier() for col in columns)):
        return source, None
    keep = {*members.receipt_columns(name), date_column}
    # An existing receipt names its exact donor. Do not infer a shared body from
    # an equal vendor hash, or use a mutable row to back a published observation.
    raw = name in history.RAW
    join = (f"LEFT JOIN {raw_history.RECEIPTS} a ON a.id=t.id AND a.relation_name='{name}'"
            if raw else "")
    identity = "coalesce(a.owner_id,t.id)" if raw else "t.id"
    checks = []
    for col, kind in columns.items():
        if col in keep and col != date_column:
            continue
        lhs, rhs = f't."{col}"', f'b."{col}"'
        if kind == "JSON":
            lhs, rhs = f"encode({lhs}::VARCHAR)", f"encode({rhs}::VARCHAR)"
        checks.append(f"{lhs} IS NOT DISTINCT FROM {rhs}")
    con.execute("DROP TABLE IF EXISTS temp.main.warm_members")
    con.execute(f"""
        CREATE TEMP TABLE warm_members AS
        SELECT t.id, min(b.id) AS {members.COLUMN}
        FROM {source} t {join} JOIN {owner} b ON b.id={identity}
        WHERE t.id IS NOT NULL
        GROUP BY t.id HAVING count(*)=1 AND bool_and({" AND ".join(checks)})
    """)
    count = con.execute("SELECT count(*) FROM temp.main.warm_members").fetchone()[0]
    if not count:
        return source, None
    values = ", ".join(
        f't."{col}"' if col in keep else
        f'CASE WHEN r.{members.COLUMN} IS NULL THEN t."{col}" END AS "{col}"'
        for col in columns
    )
    query = f"""(SELECT {values}, r.{members.COLUMN} FROM {source} t
                 LEFT JOIN temp.main.warm_members r ON r.id=t.id)"""
    return query, dict(version=1, base=history.READY, name=name, rows=count)
