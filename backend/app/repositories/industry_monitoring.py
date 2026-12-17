"""Cross-sections by effective industry, keeping each security-day unique."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from duckdb import DuckDBPyConnection

from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.repositories.portfolio_monitoring import INDUSTRY_JOIN, valuation_join
from app.repositories.research_monitoring import RETURN_SCALE


@dataclass(frozen=True)
class IndustryDay:
    trade_date: date
    industry: str | None
    stocks: int
    amount: Decimal | None
    volume_covered: Decimal | None
    shares: Decimal | None
    matched: int
    native_turnover: int
    samples20: int
    positive20: int
    samples60: int
    return_sum60: int | None


def industry_days(
    db: DuckDBPyConnection,
    tag: str,
    start: date,
    end: date,
) -> list[IndustryDay]:
    rows = db.execute(
        f"""
        WITH sessions AS (
            SELECT trade_date,row_number() OVER (ORDER BY trade_date) AS seq
            FROM market.trading_calendar WHERE exchange='SH' AND is_open
              AND trade_date BETWEEN ? AND ?
        ), bars AS (
            SELECT b.symbol,b.trade_date,seq,b.close,b.amount,b.volume,b.turnover_rate,
                   CAST(b.close*10000 AS BIGINT) AS px
            FROM market.daily_bar b JOIN sessions USING(trade_date)
            WHERE {TRUSTED_STOCK_BAR} AND b.is_suspended IS FALSE AND b.close>0
        ), stocks AS (
            SELECT *,
                   CASE WHEN lag(seq,20) OVER w=seq-20 THEN lag(px,20) OVER w END AS px20,
                   CASE WHEN lag(seq,60) OVER w=seq-60 THEN lag(px,60) OVER w END AS px60
            FROM bars WINDOW w AS (PARTITION BY symbol ORDER BY seq)
        ), classified AS (
            SELECT b.*,h.industry,v.free_shares_a,
                   v.free_shares_a>0 AND b.volume IS NOT NULL AS matched,
                   count(*) OVER (PARTITION BY b.symbol,b.trade_date) AS copies
            FROM stocks b {INDUSTRY_JOIN} {valuation_join(tag)}
        )
        SELECT trade_date,industry,count(*),
               CASE WHEN count(amount)=count(*) THEN sum(amount) END,
               sum(volume) FILTER (matched),sum(free_shares_a) FILTER (matched),
               count(*) FILTER (matched), count(turnover_rate),
               count(px20),count(*) FILTER (px>px20),count(px60),
               sum(((px-px60)::HUGEINT * {RETURN_SCALE}) // px60),
               max(copies)
        FROM classified GROUP BY trade_date,industry ORDER BY trade_date,industry
        """,
        [start, end],
    ).fetchall()
    if any(row[-1] != 1 for row in rows):
        raise ValueError("Overlapping industry or valuation observations")
    return [IndustryDay(*row[:-1]) for row in rows]


def style_closes(db: DuckDBPyConnection, symbols: list[str], dates: list[date]):
    return db.execute(
        """SELECT symbol,trade_date,close FROM market.daily_bar
           WHERE security_type='index' AND adjust_type='none' AND quality_status='trusted'
             AND is_suspect IS FALSE AND is_suspended IS FALSE AND close>0
             AND symbol IN (SELECT unnest(?)) AND trade_date IN (SELECT unnest(?))
           ORDER BY symbol,trade_date""",
        [symbols, dates],
    ).fetchall()
