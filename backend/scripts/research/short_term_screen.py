"""Read-only, pre-registered short-horizon price diagnostics on frozen market snapshot 131."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import date
from itertools import groupby
from pathlib import Path

import duckdb

from app.database import lake_binding
from scripts.research import (
    dynamic_stock_universe as pv,
    main_board_eligibility as scope,
    migrate_research_lake as migration,
    replay_dynamic_stock_pool as replay,
    short_term_breadth as breadth,
    short_term_statistics as report,
)

START = date(2021, 1, 18)
END = date(2026, 12, 25)
HISTORY = 80
BLOCK = 120
TAIL = max(report.HORIZONS) + 1
TABLES = ("daily_bar", "security", "security_status_event", "trading_calendar", "corporate_action")


def connect(data):
    con = duckdb.connect(config={
        "threads": 2, "memory_limit": "2800MB", "max_temp_directory_size": "0B",
        "preserve_insertion_order": False,
    })
    try:
        migration.attach(con, data / lake_binding.GENERATION, snapshot=131)
        con.execute("""
            CREATE SCHEMA market;
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
        """)
        for table in TABLES:
            con.execute(f"CREATE VIEW market.{table} AS FROM lake.market.{table}")
        for table in ("security", "trading_calendar"):
            con.execute(f"CREATE VIEW control.market.{table} AS FROM lake.market.{table}")
        con.execute("CREATE VIEW security AS FROM market.security")
        return con
    except BaseException:
        con.close()
        raise


def calendar(con):
    days = [r[0] for r in con.execute("""
        SELECT trade_date FROM market.trading_calendar
        WHERE exchange='SH' AND is_open AND trade_date<=? ORDER BY trade_date
    """, [END]).fetchall()]
    days = days[days.index(START)-HISTORY:]
    if len(days) != HISTORY+1440 or days[HISTORY] != START or days[-1] != END:
        raise ValueError("unexpected sample or insufficient history")
    scope.verify_days(con, days)
    return days


def prepare_quotes(con, first, last):
    # Eligibility uses only the signal day's status. The other flags DESCRIBE the
    # future endpoints. Keep missing statuses, unknown bands and blocked prices.
    con.execute("""
        CREATE TEMP TABLE quotes AS
        WITH state AS (
            SELECT symbol,trade_date,
                bool_and(coalesce(status='normal' AND length(trim(source_name))>0
                         AND batch_id IS NOT NULL, false)) AS normal
            FROM market.security_status_event WHERE trade_date BETWEEN ? AND ?
            GROUP BY symbol, trade_date
        )
        SELECT l.symbol,l.seq,l.segment,l.adjusted_open,
               coalesce(s.normal,false) AND
                 lower(trim(coalesce(b.special_treatment_status,''))) IN ('normal','none','')
                 AS normal,
               coalesce(b.limit_up>b.limit_down AND b.limit_down>0,false) AS bands,
               coalesce(b.open>=b.limit_up OR b.open<b.limit_down,false) AS buy_risk,
               coalesce(b.open<=b.limit_down OR b.open>b.limit_up,false) AS sell_risk
        FROM label_bars l JOIN market.daily_bar b USING(symbol,trade_date)
        LEFT JOIN state s USING(symbol,trade_date)
        WHERE l.trade_date BETWEEN ? AND ?
    """, [first, last, first, last])
    if con.execute("""
        SELECT 1 FROM quotes GROUP BY symbol,seq HAVING count(*)>1 LIMIT 1
    """).fetchone():
        raise ValueError("duplicate label endpoints")


def observations(con, first, last):
    columns, joins = [], []
    for n, offset in enumerate([1, *(h+1 for h in report.HORIZONS)]):
        risk = "buy_risk" if not n else "sell_risk"
        columns.append(f"q{n}.adjusted_open,q{n}.bands,q{n}.{risk},q{n}.normal")
        joins.append(f"""
            LEFT JOIN quotes q{n} ON q{n}.symbol=p.symbol AND q{n}.seq=p.seq+{offset}
                                  AND q{n}.segment=b.segment
        """)
    # No future field is used as a filter, to form a group or to set a threshold.
    result = con.execute(f"""
        SELECT p.trade_date,p.symbol,p.liquidity_20,p.volatility_20,p.momentum_60,
               p.momentum_20,p.reversal_5,p.abnormal_volume_pressure,p.close,p.ret_1d,
               {','.join(columns)}
        FROM panel p JOIN quotes b USING (symbol,seq)
        {' '.join(joins)}
        WHERE p.trade_date BETWEEN ? AND ? AND b.normal
          AND p.liquidity_20 IS NOT NULL AND p.volatility_20 IS NOT NULL
        ORDER BY p.trade_date,p.symbol
    """, [first, last])
    stream = (row for block in iter(lambda: result.fetchmany(4096), []) for row in block)
    yield from groupby(stream, key=lambda row: row[0])


def block(data, history, signals, end):
    with connect(data) as con:
        replay.set_market_dates(con, history, end)
        universe = scope.catalog(con)
        pv.build_history(
            con, break_ambiguous_actions=True, include_label_bars=True, ordered_market=True,
        )
        prepare_quotes(con, signals[0], end)
        sections = observations(con, signals[0], signals[-1])
        for expected, (day, rows) in zip(signals, sections, strict=True):
            if expected != day:
                raise ValueError("incomplete signal calendar")
            selected = [r for r in rows if universe.admits(r[1], day)]
            yield report.section(day, selected)


def sealed(data):
    receipt = lake_binding.receipt(data)
    if receipt != migration.verify_ready(data / lake_binding.GENERATION):
        raise ValueError("unverified snapshot")
    return receipt["source"]


def fingerprints():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (
        Path(__file__), Path(report.__file__), Path(pv.__file__), Path(breadth.__file__),
    )}


def run(data):
    data = data.resolve(strict=True)
    code = fingerprints()
    source = sealed(data)
    with connect(data) as con:
        days = calendar(con)
    sample = days[HISTORY:]
    daily, census = [], Counter()
    for i in range(0, len(sample)-TAIL, BLOCK):
        signals = sample[i:min(i+BLOCK, len(sample)-TAIL)]
        for day, counts in block(data, days[i], signals, sample[i+len(signals)+TAIL-1]):
            daily.append(day)
            census.update(counts)
        print(f"{signals[-1]}: {len(daily)} signal dates", file=sys.stderr, flush=True)
    if sealed(data) != source or fingerprints() != code:
        raise ValueError("snapshot or research code changed during observation")
    return dict(
        research_only=True, snapshot=131, receipt=lake_binding.READY, source=source,
        factors=pv.VERSION, duckdb=duckdb.__version__, census=dict(census),
        code=code, timing=breadth.study(sample, daily),
        **report.summarize(sample, daily),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="existing sealed backend/data")
    print(json.dumps(run(parser.parse_args().data), ensure_ascii=False, indent=2, default=str))
