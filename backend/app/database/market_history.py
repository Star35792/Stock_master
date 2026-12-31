"""Fixed control memberships. Published history is never selected by latest tag."""

from pathlib import Path

import duckdb

from app.database import (
    lake_binding as lake,
    raw_history,
    sealed_lake as seal,
    version_members as vm,
)

ROOT = Path("shared_lake/v4c")
READY = "db6237d63964c8799b1dbd29d92ed661da01729123bd10fdb26dc76bfb2a8e48"
DAILY = "market.daily_bar"
ADJUSTMENT = "market.adjustment_factor"
VALUATION = "market.valuation_snapshot"
STATEMENT = "fundamental.financial_statement"
INDICATOR = "fundamental.financial_indicator"
REVISION = "fundamental.financial_statement_revision"
STATEMENT_KEY = ("symbol", "statement_type", "period", "fiscal_year", "fiscal_period")
RAW = {raw_history.DAILY, raw_history.FINANCE}
KEYS = {
    raw_history.DAILY: ("id",),
    raw_history.FINANCE: ("id",),
    DAILY: ("symbol", "trade_date", "adjust_type"),
    ADJUSTMENT: ("symbol", "trade_date", "adjust_type", "source_name", "version"),
    VALUATION: ("symbol", "trade_date", "source_name"),
    STATEMENT: STATEMENT_KEY,
    INDICATOR: ("symbol", "report", "ability", "indicator_name"),
    REVISION: (*STATEMENT_KEY, "revision_no"),
}
MASKS = "control_history.masked"
LABELS = "control_history.adjustment_labels"
SOURCES = {
    DAILY: vm.DELISTED + vm.DAILY,
    ADJUSTMENT: vm.REFRESH + vm.ADJUSTMENT,
    STATEMENT: vm.REFRESH + vm.FINANCIAL,
}


def base(name):
    if name not in KEYS:
        raise ValueError(name)
    return "control_history." + ("raw_" if name in RAW else "") + name.split(".")[1]


def queries(data, info):
    from app.database import shared_lake

    result = {}
    layers = raw_history.membership(raw_history.sources(data, info))
    for name, key in SOURCES.items():
        binding = shared_lake.binding(data / "warm/exported" / key)
        if not binding:
            raise ValueError(f"missing historical input {key}")
        layers[name] = binding[1]
    for name in KEYS:
        if name == DAILY:
            # The December projection restores superseded control rows first.
            # Only the reconciled *additional* tail belongs beside those rows.
            source = (f"(SELECT * FROM {layers[name]} UNION ALL BY NAME "
                      f"SELECT * FROM {vm.sealed(data, 'tail/daily_bar')})")
        elif name in layers:
            source = layers[name]
        else:
            source = vm.sealed(data, name.replace(".", "/"))
        result[base(name)] = f"SELECT * FROM {source}"
        result[name] = visible(name)
    return result


def effective(name):
    if name != ADJUSTMENT:
        return base(name)
    return f"""(SELECT b.* REPLACE (
            CASE WHEN l.id IS NULL THEN b.release_id ELSE l.release_id END AS release_id,
            CASE WHEN l.id IS NULL THEN b.updated_at ELSE l.updated_at END AS updated_at
        ) FROM {base(name)} b LEFT JOIN {LABELS} l ON b.id=l.id)"""


def physical(name):
    return f"""SELECT b.* FROM {effective(name)} b
        ANTI JOIN {MASKS} m ON m.relation_name='{name}' AND m.id=b.id
        UNION ALL SELECT * FROM {name}_hot"""


def visible(name):
    rows = physical(name)
    return raw_history.visible(name, rows) if name in RAW else rows


def installed(c, catalog):
    c.execute("""
        SELECT 1 FROM duckdb_tables() WHERE database_name=?
        AND schema_name='control_history' AND table_name='masked'
    """, [catalog])
    return bool(c.fetchone())


def definitions(c, catalog):
    c.execute("""
        SELECT schema_name||'.'||view_name,sql FROM duckdb_views()
        WHERE database_name=? AND NOT internal
    """, [catalog])
    names = {*KEYS, *map(base, KEYS)}
    return {k: v for k, v in c.fetchall() if k in names or k.startswith("control_history.")}


def receipt(data):
    from app.database import originals, shared_lake

    info = seal.read(data / ROOT, READY)
    if (info["parent"] != originals.READY or info["duckdb"] != duckdb.__version__
            or info["evidence"] != shared_lake.READY or info["research"] != lake.READY
            or seal.fingerprint(queries(data, info)) != info["projection"]):
        raise ValueError("unrecognized control history")
    return info


def validate(c, catalog, data):
    present = installed(c, catalog)
    views = definitions(c, catalog)
    c.execute("""
        SELECT schema_name||'.'||table_name FROM duckdb_tables()
        WHERE database_name=? AND NOT internal
    """, [catalog])
    tables = {row[0] for row in c.fetchall()}
    required = {MASKS, LABELS, raw_history.RECEIPTS, raw_history.WRITERS,
                *(name + "_hot" for name in KEYS)}
    if not required.intersection(tables) and not any(
        name.startswith("control_history.") for name in views
    ):
        if data is not None and ((data / "shared-v4c-transition.json").exists()
                                 or (data / ".retiring-v4c").exists()):
            # The research database shares this directory and the engine listener.
            c.execute("SELECT path FROM duckdb_databases() WHERE database_name=?", [catalog])
            path = c.fetchone()
            if path and path[0] and Path(path[0]).absolute() == data / "stock_master.duckdb":
                raise ValueError("control history layout missing after publication")
        return False
    if not present or not required <= tables or views.keys() != {*KEYS, *map(base, KEYS)}:
        raise ValueError("incomplete control history")
    expected = receipt(data)
    if seal.fingerprint(views) != expected["views"]:
        detail = ""
        reference = expected.get("views_sql")
        if isinstance(reference, dict):
            diff = next(
                (f"{name}: {reference.get(name)!r} != {sql!r}"
                 for name, sql in views.items() if reference.get(name) != sql),
                "",
            )
            if diff:
                detail = f" ({diff[:400]})"
        raise ValueError("changed control history views" + detail)
    return True
