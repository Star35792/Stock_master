"""positions.db 的 SQLite 兼容升级：补列 + CHECK 重建不得丢行。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.database.positions_session import apply_positions_schema_compatibility

_OLD_SCHEMA = (
    """
    CREATE TABLE position_book (
        id INTEGER NOT NULL PRIMARY KEY,
        name VARCHAR(100) NOT NULL,
        cash_quants BIGINT DEFAULT 0 NOT NULL,
        note VARCHAR(200),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE position_trade (
        id INTEGER NOT NULL PRIMARY KEY,
        book_id INTEGER NOT NULL,
        symbol VARCHAR(20) NOT NULL,
        side VARCHAR(10) NOT NULL,
        quantity INTEGER NOT NULL,
        price_quants BIGINT NOT NULL,
        fee_quants BIGINT DEFAULT 0 NOT NULL,
        trade_date DATE NOT NULL,
        note TEXT,
        idempotency_key VARCHAR(100) NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
        CONSTRAINT ck_position_trade_side CHECK (side in ('buy', 'sell')),
        CONSTRAINT ck_position_trade_price CHECK (price_quants > 0),
        FOREIGN KEY (book_id) REFERENCES position_book (id)
    )
    """,
    "CREATE UNIQUE INDEX uq_position_trade_idempotency_key "
    "ON position_trade (idempotency_key)",
    "CREATE INDEX ix_position_trade_book_date ON position_trade (book_id, trade_date)",
)


@pytest.fixture
def legacy_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        for statement in _OLD_SCHEMA:
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            "INSERT INTO position_book (id, name, cash_quants) VALUES (1, '旧账本', 0)"
        )
        conn.exec_driver_sql(
            "INSERT INTO position_trade (id, book_id, symbol, side, quantity, "
            "price_quants, fee_quants, trade_date, idempotency_key) "
            "VALUES (1, 1, '601916.SH', 'buy', 1000, 30000, 0, '2026-10-28', 'legacy-1')"
        )
        conn.exec_driver_sql(
            "INSERT INTO position_trade (id, book_id, symbol, side, quantity, "
            "price_quants, fee_quants, trade_date, idempotency_key) "
            "VALUES (2, 1, '601916.SH', 'sell', 400, 32000, 0, '2026-10-29', 'legacy-2')"
        )
    return engine


def _columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def test_compatibility_upgrade_adds_columns_and_keeps_rows(legacy_engine):
    changes = apply_positions_schema_compatibility(legacy_engine)

    assert any("position_book.source_name" in item for item in changes)
    assert any("position_trade.rebuild(transfer_in)" in item for item in changes)

    book_columns = _columns(legacy_engine, "position_book")
    assert {"source_name", "external_key", "last_synced_at"} <= book_columns
    trade_columns = _columns(legacy_engine, "position_trade")
    assert {"source_name", "security_name"} <= trade_columns

    with legacy_engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT id, symbol, side, quantity, idempotency_key, source_name "
            "FROM position_trade ORDER BY id"
        ).fetchall()
        ddl = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'position_trade'"
        ).scalar()
        indexes = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'position_trade'"
            ).fetchall()
        }

    # 重建不得丢行，也不得改写既有事实。
    assert [tuple(row)[:5] for row in rows] == [
        (1, "601916.SH", "buy", 1000, "legacy-1"),
        (2, "601916.SH", "sell", 400, "legacy-2"),
    ]
    assert all(row[5] == "manual" for row in rows)
    assert "transfer_in" in (ddl or "")
    assert {"ix_position_trade_book_date", "uq_position_trade_idempotency_key"} <= indexes


def test_compatibility_upgrade_is_idempotent(legacy_engine):
    apply_positions_schema_compatibility(legacy_engine)
    assert apply_positions_schema_compatibility(legacy_engine) == []


def test_transfer_in_is_accepted_after_upgrade(legacy_engine):
    apply_positions_schema_compatibility(legacy_engine)
    with legacy_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO position_trade (book_id, symbol, side, quantity, "
            "price_quants, fee_quants, trade_date, idempotency_key) "
            "VALUES (1, '159516.SZ', 'transfer_in', 4100, 0, 0, '2026-07-09', 'legacy-3')"
        )
        count = conn.exec_driver_sql("SELECT count(*) FROM position_trade").scalar()
    assert count == 3
