"""Read-only inputs for factor and market diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby

import duckdb

from app.config.settings import settings
from app.repositories.market.price_limit_evidence import TRUSTED_STOCK_BAR
from app.repositories.warm_layer import WarmLayerStore


@dataclass(frozen=True)
class Profile:
    trade_date: date
    rank_ic: Decimal | None
    code_version: str
    eligibility: str


def read_profiles(
    cutoff: date,
    factor_name: str | None,
    factor_version: str | None,
) -> tuple[list[date], dict[tuple[str, str], list[Profile]]]:
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        days = db.execute(
            """SELECT trade_date FROM market.trading_calendar
               WHERE exchange='SH' AND is_open AND trade_date <= ? ORDER BY trade_date""",
            [cutoff],
        ).fetchall()
        if len(days) < 2:
            return [day for (day,) in days], {}
        rows = db.execute(
            """SELECT factor_name, factor_version, trade_date, rank_ic_1d, code_version,
                      evidence_eligibility
               FROM factor.factor_profile
               WHERE trade_date < ? AND (? IS NULL OR factor_name = ?)
                 AND (? IS NULL OR factor_version = ?)
               ORDER BY factor_name, factor_version, trade_date""",
            [days[-1][0], factor_name, factor_name, factor_version, factor_version],
        ).fetchall()
    return [day for (day,) in days], {
        key: [Profile(*row[2:]) for row in group]
        for key, group in groupby(rows, key=lambda row: row[:2])
    }


@dataclass(frozen=True)
class MarketDay:
    trade_date: date
    stocks: int
    amount: Decimal | None
    volume: Decimal | None
    turnover_count: int
    returns: int
    return_sum: int | None
    return_squares: int | None
    up: int
    down: int
    samples20: int
    above20: int
    highs: int
    lows: int
    samples60: int
    above60: int


# DuckDB true division returns DOUBLE even for DECIMAL. Keep daily returns as
# signed fixed-point integers for both moments, then divide in Decimal.
RETURN_SCALE = 100_000_000


def market_days(
    db: duckdb.DuckDBPyConnection,
    start: date | None,
    end: date,
    history: int,
) -> list[MarketDay]:
    rows = db.execute(
        f"""
        WITH calendar AS (
            SELECT trade_date, row_number() OVER (ORDER BY trade_date) AS seq
            FROM market.trading_calendar
            WHERE exchange='SH' AND is_open AND trade_date <= $end_date
        ), days AS (
            SELECT * FROM calendar WHERE seq >=
                (SELECT count(*) + 1 FROM calendar WHERE trade_date < $start_date) - $history
        ), prices AS (
            SELECT d.trade_date, d.seq, b.symbol, b.amount, b.volume, b.turnover_rate,
                   CAST(b.close * 10000 AS BIGINT) AS px
            FROM market.daily_bar b JOIN days d ON b.trade_date = d.trade_date
            WHERE {TRUSTED_STOCK_BAR} AND b.is_suspended IS FALSE AND b.close > 0
        ), frames AS (
            SELECT trade_date, amount, volume, turnover_rate, px,
                   CASE WHEN lag(seq) OVER w = seq-1 THEN lag(px) OVER w END AS prev,
                   lag(seq,19) OVER w = seq-19 AS valid20,
                   lag(seq,59) OVER w = seq-59 AS valid60,
                   sum(px) OVER m20 AS sum20, sum(px) OVER m60 AS sum60,
                   max(px) OVER prev19 AS high19, min(px) OVER prev19 AS low19
            FROM prices
            WINDOW w AS (PARTITION BY symbol ORDER BY seq),
                   m20 AS (w ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                   m60 AS (w ROWS BETWEEN 59 PRECEDING AND CURRENT ROW),
                   prev19 AS (w ROWS BETWEEN 19 PRECEDING AND 1 PRECEDING)
        ), samples AS (
            SELECT *, ((px - prev)::HUGEINT * {RETURN_SCALE}) // prev AS ret
            FROM frames
        )
        SELECT trade_date, count(px),
               CASE WHEN count(amount)=count(px) THEN sum(amount) END,
               CASE WHEN count(volume)=count(px) THEN sum(volume) END,
               count(turnover_rate), count(ret), sum(ret), sum(ret * ret),
               count(*) FILTER (px>prev), count(*) FILTER (px<prev),
               count(*) FILTER (valid20), count(*) FILTER (valid20 AND px*20>sum20),
               count(*) FILTER (valid20 AND px>high19), count(*) FILTER (valid20 AND px<low19),
               count(*) FILTER (valid60), count(*) FILTER (valid60 AND px*60>sum60)
        FROM days LEFT JOIN samples USING (trade_date)
        GROUP BY trade_date ORDER BY trade_date
        """,
        {"start_date": start, "end_date": end, "history": history},
    ).fetchall()
    return [MarketDay(*row) for row in rows]


def checked_release(store: WarmLayerStore, release: str | None, schema: str, table: str) -> str:
    from app.repositories.warm_layer import partition_inventory

    tag = release or settings.research_release_tag or store.latest_release_tag
    known = {item["release_tag"] for item in store.list_releases()}
    if not tag or tag not in known:
        raise ValueError(f"Unknown or incomplete warm release for {schema}.{table}")
    for parent in store.release_lineage(tag):
        if parent not in known or not store._release_is_complete(parent):
            raise ValueError(f"Incomplete warm lineage: {parent}")
        mode = store.table_mode_for(parent, schema, table)
        path = store.release_path(parent) / schema / table
        if mode and not partition_inventory(path):
            raise ValueError(f"Missing {schema}.{table} partitions: {parent}")
        if mode == "snapshot":
            break
    if not store.table_globs(schema, table, tag):
        raise ValueError(f"No {schema}.{table} in warm release")
    return tag


@contextmanager
def warm_market(
    release: str | None = None,
) -> Iterator[tuple[str, duckdb.DuckDBPyConnection]]:
    store = WarmLayerStore()
    tag = checked_release(store, release, "market", "daily_bar")
    with store.connect(release_tag=tag, read_only=True, attach_control=True) as db:
        yield tag, db


def read_market(
    start: date | None,
    end: date,
    history: int,
    release: str | None,
) -> tuple[str, list[MarketDay]]:
    with warm_market(release) as (tag, db):
        return tag, market_days(db, start, end, history)
