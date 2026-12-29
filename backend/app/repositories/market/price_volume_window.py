"""Bounded read queries on a WarmLayerStore connection for one stock at one close."""

from datetime import date
from decimal import Decimal
from typing import NamedTuple

from duckdb import DuckDBPyConnection

from app.config.data_contracts import (
    PRODUCTION_ADJUSTMENT_FACTOR_SOURCE,
    PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
)


class PriceRow(NamedTuple):
    trade_date: date
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source: str
    raw_id: int
    multiplier: Decimal
    release_id: str
    curated_high: Decimal
    curated_low: Decimal
    curated_close: Decimal
    curated_volume: Decimal
    curated_factor: Decimal


class Release(NamedTuple):
    dataset: str
    release_id: str
    quality_status: str
    min_date: date | None
    max_date: date | None
    parent_release_id: str | None


def releases(con: DuckDBPyConnection) -> list[Release]:
    rows = con.execute("""
        SELECT dataset, release_id, quality_status, min_date, max_date, parent_release_id
        FROM lake.release
        WHERE is_active AND dataset IN ('curated.prices_qfq', 'market.daily_bar_qfq')
        ORDER BY dataset
    """).fetchall()
    return [Release(*row) for row in rows]


def sessions(con: DuckDBPyConnection, exchange: str, end: date, count: int) -> list[date]:
    days = con.execute("""
        SELECT trade_date FROM market.trading_calendar
        WHERE exchange = ? AND is_open AND trade_date <= ?
        ORDER BY trade_date DESC LIMIT ?
    """, [exchange, end, count]).fetchall()
    return [d for d, in reversed(days)]


def actions(con: DuckDBPyConnection, symbol: str, start: date, end: date) -> list[tuple]:
    return con.execute("""
        SELECT ex_date, action_type, bonus_share_ratio, transfer_share_ratio,
               rights_issue_ratio, split_ratio
        FROM market.corporate_action
        WHERE symbol = ? AND ex_date BETWEEN ? AND ?
        ORDER BY ALL
    """, [symbol, start, end]).fetchall()


def prices(con: DuckDBPyConnection, symbol: str, start: date, end: date) -> list[PriceRow]:
    rows = con.execute("""
        SELECT b.trade_date, b.high, b.low, b.close, b.volume, b.source_name,
               b.selected_raw_id, a.factor, a.release_id,
               q.high, q.low, q.close, q.volume, q.qfq_factor
        FROM market.daily_bar b
        JOIN market.adjustment_factor a USING (symbol, trade_date)
        JOIN market.prices_qfq q USING (symbol, trade_date)
        WHERE b.symbol = ? AND b.trade_date BETWEEN ? AND ?
          AND b.security_type = 'stock' AND b.adjust_type = 'none'
          AND b.quality_status = 'trusted' AND b.is_suspect IS FALSE AND b.is_suspended IS FALSE
          AND a.adjust_type = 'qfq' AND a.quality_status = 'trusted'
          AND a.source_name = ? AND a.version = ? AND q.security_type = 'stock'
        ORDER BY b.trade_date
    """, [
        symbol, start, end,
        PRODUCTION_ADJUSTMENT_FACTOR_SOURCE, PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
    ]).fetchall()
    return [PriceRow(*row) for row in rows]
