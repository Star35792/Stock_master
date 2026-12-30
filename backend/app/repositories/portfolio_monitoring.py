"""Read immutable portfolio inputs and historical market data for diagnostics."""

from datetime import date
from pathlib import Path

from duckdb import DuckDBPyConnection

from app.database import lake_binding as lake_files
from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.repositories.research_monitoring import checked_release
from app.repositories.warm_layer import WarmLayerStore

# Industry intervals are left-closed, right-open. Never fall back to today's label.
INDUSTRY_JOIN = """
    LEFT JOIN market.security_industry_history h
      ON h.symbol=b.symbol AND h.source_name='sw_industry_history'
     AND h.effective_from<=b.trade_date
     AND (h.effective_to IS NULL OR b.trade_date<h.effective_to)
"""


def position_rows(db: DuckDBPyConnection, source: str, key: int) -> tuple:
    if source == "plan":
        header = db.execute(
            "SELECT as_of_date,total_equity,cash_after FROM portfolio.portfolio_plan WHERE id=?",
            [key],
        ).fetchone()
        rows = db.execute(
            """SELECT symbol,target_quantity,price,final_weight
               FROM portfolio.portfolio_target WHERE plan_id=? ORDER BY symbol""",
            [key],
        ).fetchall()
    elif source == "paper_snapshot":
        header = db.execute(
            """SELECT valuation_date,total_equity,cash_balance
               FROM trade.paper_account_equity_snapshot WHERE id=?""",
            [key],
        ).fetchone()
        rows = db.execute(
            """SELECT symbol,quantity,price,market_value,bar_trade_date,adjust_type,
                      quality_status,is_suspect
               FROM trade.paper_account_equity_component WHERE snapshot_id=? ORDER BY symbol""",
            [key],
        ).fetchall()
    else:
        raise ValueError("Unknown portfolio source")
    if not header:
        raise ValueError(f"No {source} with id {key}")
    return header, rows


def active_qfq(db: DuckDBPyConnection) -> tuple:
    rows = db.execute(
        """SELECT release_id, checksum, min_date, max_date, quality_status FROM lake.release
           WHERE dataset='curated.prices_qfq' AND is_active"""
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("Expected a single active curated.prices_qfq release")
    return rows[0]


def open_days(db: DuckDBPyConnection, end: date, exchange: str, count: int) -> list[date]:
    rows = db.execute(
        """SELECT trade_date FROM market.trading_calendar
           WHERE exchange=? AND is_open AND trade_date<=? ORDER BY trade_date DESC LIMIT ?""",
        [exchange, end, count],
    ).fetchall()
    return [day for (day,) in reversed(rows)]


def price_rows(db: DuckDBPyConnection, path: Path, symbols: list[str], days: list[date]):
    return db.execute(
        """SELECT symbol, trade_date, close FROM read_parquet(?, hive_partitioning=true)
           WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
           ORDER BY symbol,trade_date""",
        [lake_files.qfq_files(path), symbols, days[0], days[-1]],
    ).fetchall()


def membership(db: DuckDBPyConnection, symbols: list[str], day: date):
    return db.execute(
        f"""WITH b AS (SELECT unnest(?) AS symbol, ?::DATE AS trade_date)
            SELECT b.symbol,s.list_date,s.delist_date,h.industry,s.security_type
            FROM b LEFT JOIN market.security s USING(symbol)
            {INDUSTRY_JOIN} ORDER BY b.symbol""",
        [symbols, day],
    ).fetchall()


def valuation_join(tag: str) -> str:
    store = WarmLayerStore()
    if not store.table_globs("research", "valuation_history", tag):
        return """LEFT JOIN (SELECT NULL::DECIMAL AS float_market_cap,
                    NULL::DECIMAL AS free_shares_a, NULL::DECIMAL AS total_market_cap,
                    NULL::DECIMAL AS pe_ttm) v ON false"""
    checked_release(store, tag, "research", "valuation_history")
    return """LEFT JOIN research.valuation_history v
        ON v.symbol=b.symbol AND v.trade_date=b.trade_date AND v.close=b.close"""


def industry_benchmark(db: DuckDBPyConnection, tag: str, day: date):
    return db.execute(
        f"""SELECT b.symbol, h.industry, v.float_market_cap
            FROM market.daily_bar b {INDUSTRY_JOIN} {valuation_join(tag)}
            WHERE {TRUSTED_STOCK_BAR} AND b.trade_date=? AND b.close>0 AND b.is_suspended IS FALSE
            ORDER BY b.symbol""",
        [day],
    ).fetchall()
