"""Guard all application DuckDB engines, including standalone import scripts."""

from pathlib import Path

from duckdb_engine import Dialect
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.database.lake_binding import validate_control
from app.utils.duckdb_write_lock import assert_stable


@event.listens_for(Dialect, "do_connect")
def _before_open(dialect, record, args, kwargs):
    # Check before DBAPI.connect can implicitly create a missing control file.
    path = kwargs.get("database") or (args[0] if args else None)
    if path and path != ":memory:":
        file = Path(path).absolute()
        data = file.parent
        assert_stable(data)
        if (file.name == "stock_master.duckdb" and not file.is_file()
                and any((data / f"shared-{v}-transition.json").exists()
                        for v in ("v3", "v4a", "v4b", "v4c"))):
            raise RuntimeError("refusing to replace a missing published control database")


@event.listens_for(Engine, "connect")
def _set_duckdb_session_timezone(dbapi_connection, connection_record) -> None:
    """Pin every DuckDB connection to UTC.

    DuckDB stores TIMESTAMPTZ as UTC but renders it in the session timezone on
    read. Without this, ``datetime.isoformat()`` round-trips shift the offset
    (e.g. ``+00:00`` -> ``+08:00``), which changes payload hashes even though the
    instant is unchanged. Pinning UTC keeps the process timezone-stable, matching
    the previous PostgreSQL-in-UTC behavior. Guarded to DuckDB connections so it
    stays inert for any other dialect.
    """
    if not type(dbapi_connection).__module__.startswith("duckdb"):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET TimeZone='UTC'")
        validate_control(cursor)
    finally:
        cursor.close()
