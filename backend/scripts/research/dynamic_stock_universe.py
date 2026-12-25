"""Point-in-time counterpart of the warm 16-factor release, in memory only.

Use market facts, never the whole-period exclusion set.  Each valid bar joins
its security lifetime and the session grid.  Missing prices break trailing
windows but cannot change earlier ranks.  Corporate actions enter on the first
observed ex session, without a future normalization date.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import duckdb

from app.services.training_factor_selector import TrainingSelectionPolicy, _select_from_daily_ics
from app.strategies import FactorScoreSpec, MultiFactorStrategy, StrategyFactorFrame
from scripts.factors.backfill_warm_factors import KNOWN_FACTORS, _metrics_sql, factor_expressions

VERSION = "pv16-asof-v1"
# A trailing drawdown takes 20 minima of 20-price peaks. Volatility_20
# takes 19 returns, and the 60-return regressions need 61 closes.
HISTORY = {
    "ret_1d": 2,
    "volume_chg_1d": 2,
    "ma_gap_5": 5,
    "momentum_5": 6,
    "reversal_5": 6,
    "volatility_5": 6,
    "volatility_20": 20,
    "downside_volatility_20": 20,
    "liquidity_20": 20,
    "volume_stability_20": 20,
    "momentum_20": 21,
    "abnormal_volume_pressure": 21,
    "max_drawdown_20": 39,
    "momentum_60": 61,
    "beta_60": 61,
    "residual_volatility_60": 61,
}


def build_history(con: duckdb.DuckDBPyConnection) -> None:
    """Inputs are market.daily_bar, security, sessions and actions views."""
    # An incomplete rights record cannot justify a zero adjustment. Only
    # break the series on that date, never remove the security's past rows.
    con.execute("""
        CREATE TEMP VIEW invalid_rights AS
        SELECT symbol, ex_date FROM actions WHERE action_type='rights_issue'
          AND (coalesce(rights_issue_ratio, 0)<=0 OR coalesce(rights_issue_price, 0)<=0)
    """)
    con.execute("""
        CREATE TEMP TABLE observed AS
        SELECT b.symbol, b.trade_date, b.close, b.volume, b.amount, b.security_type,
               s.seq - row_number() OVER (
                   PARTITION BY b.symbol ORDER BY b.trade_date
               ) AS segment
        FROM market.daily_bar b JOIN sessions s USING (trade_date)
        JOIN security u USING (symbol)
        WHERE b.security_type='stock' AND u.security_type='stock'
          AND b.trade_date >= u.list_date
          AND (u.delist_date IS NULL OR b.trade_date < u.delist_date)
          AND b.adjust_type='none' AND b.quality_status='trusted'
          AND NOT coalesce(b.is_suspect, false) AND b.is_suspended IS FALSE
          AND b.close>0 AND b.open>0 AND b.volume>0 AND b.amount>0
          AND NOT EXISTS (SELECT 1 FROM invalid_rights r
                          WHERE r.symbol=b.symbol AND r.ex_date=b.trade_date)
    """)
    if con.execute("""
        SELECT 1 FROM observed GROUP BY symbol,trade_date HAVING count(*)>1 LIMIT 1
    """).fetchone():
        raise ValueError("ambiguous stock bar or security lifetime")
    # Decimal multipliers only change on ex dates. A missing session resets
    # the price series, so no return or lookback bridges an unknown price.
    events = con.execute("""
        SELECT a.symbol, a.ex_date, b.close, a.cash_dividend, a.bonus_share_ratio,
               a.transfer_share_ratio, a.rights_issue_ratio, a.rights_issue_price,
               a.split_ratio, a.action_type
        FROM actions a JOIN sessions s ON s.trade_date=a.ex_date
        JOIN sessions p ON p.seq=s.seq-1
        JOIN observed b ON b.symbol=a.symbol AND b.trade_date=p.trade_date
        JOIN observed x ON x.symbol=a.symbol AND x.trade_date=a.ex_date
        ORDER BY 1,2
    """).fetchall()
    con.execute("""
        CREATE TEMP TABLE adjustments (
            symbol VARCHAR, effective DATE, multiplier DECIMAL(24,14),
            PRIMARY KEY (symbol, effective)
        )
    """)
    factors = {}
    changes = []
    for symbol, day, prev, cash, bonus, transfer, rights, price, split, kind in events:
        if (
            kind not in {"cash_dividend", "bonus_share", "mixed", "rights_issue"}
            or split
            or (rights and price is None)
        ):
            raise ValueError(f"unsupported adjustment for {symbol} on {day}")
        denominator = prev - (cash or 0) + (rights or 0) * (price or 0)
        shares = 1 + (bonus or 0) + (transfer or 0) + (rights or 0)
        if denominator <= 0 or shares <= 0:
            raise ValueError(f"invalid adjustment for {symbol} on {day}")
        factors[symbol] = factors.get(symbol, Decimal(1)) * prev * shares / denominator
        changes.append((symbol, day, factors[symbol]))
    if changes:
        con.executemany("INSERT INTO adjustments VALUES (?, ?, ?)", changes)
    con.execute("""
        CREATE TEMP TABLE base AS
        SELECT b.symbol, b.trade_date, b.security_type, b.volume, b.amount, b.segment,
               CAST(b.close AS DECIMAL(14,4)) * coalesce(a.multiplier, 1) AS close
        FROM observed b ASOF LEFT JOIN adjustments a
          ON b.symbol=a.symbol AND b.trade_date>=a.effective
    """)
    con.execute("DROP TABLE observed")
    con.execute(_metrics_sql(list(KNOWN_FACTORS), continuous=True))
    con.execute("DROP TABLE base")
    columns = ", ".join(
        f"CASE WHEN observations >= {HISTORY[name]} THEN "
        f"CAST({expr} AS DECIMAL(24,10)) END AS {name}"
        for name, expr in factor_expressions().items()
    )
    con.execute(f"""
        CREATE TEMP TABLE panel AS
        SELECT symbol, trade_date, close, seq, {columns}
        FROM metrics JOIN sessions USING (trade_date)
    """)
    con.execute("DROP TABLE metrics")


def _rank_ics(con: duckdb.DuckDBPyConnection) -> dict[str, dict[date, Decimal]]:
    evidence = {}
    for name in KNOWN_FACTORS:
        # On each factor's own sample, rank gives the first position in a tie
        # and the RANGE count gives the last. Their sum minus (N + 1) is
        # twice the centered average rank, with just one ordering per axis.
        rows = con.execute(f"""
            WITH ranks AS (
                SELECT trade_date,
                    rank() OVER factor_order + count(*) OVER factor_order
                        - 1 - count(*) OVER day_sample AS x,
                    rank() OVER return_order + count(*) OVER return_order
                        - 1 - count(*) OVER day_sample AS y
                FROM temp.pairs WHERE {name} IS NOT NULL
                WINDOW day_sample AS (PARTITION BY trade_date),
                    factor_order AS (day_sample ORDER BY {name}
                        RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
                    return_order AS (day_sample ORDER BY forward_return
                        RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
            )
            SELECT trade_date, sum(x*y), sum(x*x), sum(y*y)
            FROM ranks GROUP BY trade_date ORDER BY trade_date
        """).fetchall()
        evidence[name] = {
            day: Decimal(xy) / Decimal(xx * yy).sqrt() for day, xy, xx, yy in rows if xx and yy
        }
    return evidence


def daily_ics(con: duckdb.DuckDBPyConnection, start: date, end: date):
    """Compute each calendar pair once. Target prices are never a pool filter."""
    # DuckDB '/' promotes DECIMAL to DOUBLE. Divide once per pair with
    # the original selector's Decimal arithmetic to preserve return ties.
    con.create_function(
        "training_return",
        lambda target, base: target / base - 1,
        return_type=duckdb.decimal_type(38, 30),
    )
    try:
        con.execute(
            f"""
            CREATE TEMP TABLE pairs AS
            SELECT p.trade_date, {", ".join(f"p.{name}" for name in KNOWN_FACTORS)},
                   training_return(n.close, p.close) AS forward_return
            FROM panel p JOIN panel n ON n.symbol=p.symbol AND n.seq=p.seq+1
            WHERE p.trade_date>=? AND n.trade_date<=?
        """,
            [start, end],
        )
    finally:
        con.remove_function("training_return")
    try:
        return _rank_ics(con)
    finally:
        con.execute("DROP TABLE temp.pairs")


def select_window(candidates: list[FactorScoreSpec], evidence: dict, days: list[date]):
    # The last training close can be a target but never the start of a pair.
    return _select_from_daily_ics(
        policy=TrainingSelectionPolicy(),
        candidates=candidates,
        ics_by_spec={
            spec: [
                evidence[spec.factor_name][d] for d in days[:-1] if d in evidence[spec.factor_name]
            ]
            for spec in candidates
        },
        training_start_date=days[0],
        training_end_date=days[-1],
        training_days=len(days),
        price_source={"version": VERSION},
    )


class _RankBufferStrategy(MultiFactorStrategy):
    """Research only. Retain prior targets still in the top 2N, then fill by rank."""

    def _select_ranked(self, ranked: list[str], prior_selection: set[str]) -> list[str]:
        band = ranked[: 2 * self.top_n]
        retained = [s for s in band if s in prior_selection]
        entrants = [s for s in band if s not in prior_selection]
        return (retained + entrants)[: self.top_n]


def decisions(
    con,
    specs: list[FactorScoreSpec],
    dates: list[date],
    top_n: int,
    *,
    previous_symbols: set[str] | None = None,
    rank_buffer: bool = False,
):
    return decision_paths(
        con, specs, dates, top_n, previous_by_buffer={rank_buffer: previous_symbols or set()}
    )[rank_buffer]


def decision_paths(
    con,
    specs: list[FactorScoreSpec],
    dates: list[date],
    top_n: int,
    *,
    previous_by_buffer: dict[bool, set[str]],
):
    """Share only the day's immutable factor frame across selection policies."""
    strategies = {
        buffer: (_RankBufferStrategy if buffer else MultiFactorStrategy)(
            top_n=top_n, allowed_security_types={"stock"}
        )
        for buffer in previous_by_buffer
    }
    names = [s.factor_name for s in specs]
    if not names or not set(names).issubset(KNOWN_FACTORS):
        raise ValueError("invalid historical factor specification")
    paths = {buffer: ([], []) for buffer in strategies}
    previous = previous_by_buffer.copy()
    for day in dates:
        rows = con.execute(
            f"SELECT symbol, {', '.join(names)} FROM panel WHERE trade_date=? ORDER BY symbol",
            [day],
        ).fetchall()
        frame = StrategyFactorFrame.from_rows(
            as_of_date=day,
            rows_by_factor={
                spec: [
                    SimpleNamespace(symbol=r[0], trade_date=day, value=r[i])
                    for r in rows
                    if r[i] is not None
                ]
                for i, spec in enumerate(specs, 1)
            },
        )
        security_types = {r[0]: "stock" for r in rows}
        for buffer, strategy in strategies.items():
            decision = strategy.decide(
                frame=frame, security_types=security_types, previous_symbols=previous[buffer]
            )
            if not decision.scored_symbols:
                raise ValueError(f"empty decision pool on {day}")
            signals, sizes = paths[buffer]
            sizes.append(decision.scored_symbols)
            signals.extend(decision.signals)
            previous[buffer] = {s.symbol for s in decision.signals if s.target_weight > 0}
    return paths
