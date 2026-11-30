"""SQLite engine/session for the real-position ledger.

The position book uses a dedicated SQLite database, separate from agent state
and the two DuckDB stores. It is a manually kept personal ledger, so a lightweight local
SQLite file keeps it separable from the market-data pipeline. Market
prices for valuation still come from the DuckDB ``market`` trusted layer.
"""

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import settings


@event.listens_for(Engine, "connect")
def _configure_sqlite_connection(dbapi_connection, connection_record) -> None:
    """Keep SQLite durable and FK-enforced; inert for every other dialect."""
    if type(dbapi_connection).__module__ != "sqlite3":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


Path(settings.positions_db_path).parent.mkdir(parents=True, exist_ok=True)
positions_engine = create_engine(
    settings.positions_database_url,
    connect_args={"check_same_thread": False},
)
PositionsSessionLocal = sessionmaker(
    bind=positions_engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


def initialize_positions_database(bind: Engine | None = None) -> list[str]:
    """Create missing ledger tables; SQLite has no schemas to pre-create."""
    resolved_bind = bind or positions_engine

    import app.models.positions  # noqa: F401
    from app.database.positions_base import PositionsBase

    PositionsBase.metadata.create_all(bind=resolved_bind)
    return apply_positions_schema_compatibility(resolved_bind)


# --------------------------------------------------------------------------- #
# SQLite 兼容升级
#
# SQLite 没有 ``ADD COLUMN IF NOT EXISTS``，也改不了已建表上的 CHECK 约束，
# 所以这里沿用 DuckDB 侧 ``apply_schema_compatibility`` 的思路手写幂等升级：
# 缺列就补列，CHECK 不含 ``transfer_in`` 就按 ORM 定义重建一次交易表。
# --------------------------------------------------------------------------- #

_ADDED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "position_book": (
        ("source_name", "VARCHAR(40) NOT NULL DEFAULT 'manual'"),
        ("external_key", "VARCHAR(100)"),
        ("last_synced_at", "DATETIME"),
    ),
    "position_trade": (
        ("source_name", "VARCHAR(40) NOT NULL DEFAULT 'manual'"),
        ("security_name", "VARCHAR(100)"),
    ),
}


def _table_columns(conn, table: str) -> set[str]:
    rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _table_exists(conn, table: str) -> bool:
    row = conn.exec_driver_sql(
        "select name from sqlite_master where type='table' and name = ?", (table,)
    ).first()
    return row is not None


def apply_positions_schema_compatibility(bind: Engine) -> list[str]:
    """把已存在的账本库升级到当前 ORM 定义；返回实际执行的变更说明。"""

    from sqlalchemy.schema import CreateIndex, CreateTable

    from app.models.positions import PositionTrade

    changes: list[str] = []
    with bind.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            if not _table_exists(conn, table):
                continue
            existing = _table_columns(conn, table)
            for name, ddl in columns:
                if name in existing:
                    continue
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                changes.append(f"{table}.{name}")

        if _table_exists(conn, "position_trade"):
            row = conn.exec_driver_sql(
                "select sql from sqlite_master where type='table' and name='position_trade'"
            ).first()
            ddl = (row[0] or "") if row else ""
            if "transfer_in" not in ddl:
                _rebuild_position_trade(conn, PositionTrade, CreateTable)
                changes.append("position_trade.rebuild(transfer_in)")
                # 重建会随旧表一起丢掉索引，按 ORM 定义补回。
                for index in PositionTrade.__table__.indexes:
                    conn.exec_driver_sql(
                        str(CreateIndex(index, if_not_exists=True).compile(dialect=bind.dialect))
                    )
                    changes.append(f"position_trade.index({index.name})")
    return changes


def _rebuild_position_trade(conn, model, create_table) -> None:
    """按 ORM 定义重建 ``position_trade``，保留全部行。"""

    before = conn.exec_driver_sql("select count(*) from position_trade").scalar_one()
    ddl = str(create_table(model.__table__).compile(dialect=conn.engine.dialect))
    ddl = ddl.replace(
        "CREATE TABLE position_trade", "CREATE TABLE position_trade__new", 1
    )
    columns = ", ".join(column.name for column in model.__table__.columns)
    conn.exec_driver_sql(ddl)
    conn.exec_driver_sql(
        f"INSERT INTO position_trade__new ({columns}) SELECT {columns} FROM position_trade"
    )
    copied = conn.exec_driver_sql(
        "select count(*) from position_trade__new"
    ).scalar_one()
    if copied != before:
        raise RuntimeError(
            f"position_trade 重建行数不一致：原 {before} 行，拷贝 {copied} 行，已中止"
        )
    conn.exec_driver_sql("DROP TABLE position_trade")
    conn.exec_driver_sql("ALTER TABLE position_trade__new RENAME TO position_trade")


def get_positions_db() -> Generator[Session]:
    db = PositionsSessionLocal()
    try:
        yield db
    finally:
        db.close()
