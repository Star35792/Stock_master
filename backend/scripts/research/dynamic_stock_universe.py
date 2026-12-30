"""Point-in-time counterpart of the warm 16-factor release, in memory only.

Use market facts, never the whole-period exclusion set.  Each valid bar joins
its security lifetime and the session grid.  Missing prices break trailing
windows but cannot change earlier ranks.  Corporate actions enter on the first
observed ex session, without a future normalization date.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import duckdb

from app.backtest import TargetWeightSignal
from app.services.training_factor_selector import TrainingSelectionPolicy, _select_from_daily_ics
from app.strategies import FactorScoreSpec, MultiFactorStrategy, StrategyFactorFrame
from app.strategies.inputs import StrategyFactorObservation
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


def build_history(
    con: duckdb.DuckDBPyConnection, *, break_ambiguous_actions: bool = False,
    include_label_bars: bool = False, ordered_market: bool = False,
) -> None:
    """Inputs are market.daily_bar, security, sessions and actions views."""
    # An incomplete rights record cannot justify a zero adjustment. Only
    # break the series on that date, never remove the security's past rows.
    invalid_events = """
        SELECT symbol, ex_date FROM actions WHERE action_type='rights_issue'
          AND (coalesce(rights_issue_ratio, 0)<=0 OR coalesce(rights_issue_price, 0)<=0)
    """
    if break_ambiguous_actions:
        # Don't guess a combined distribution. Break both the return pair and
        # all trailing windows here. Execution still rejects ambiguous events.
        invalid_events += """
            UNION ALL SELECT symbol, ex_date FROM actions
            GROUP BY symbol, ex_date HAVING count(*) > 1
        """
    con.execute("CREATE TEMP VIEW invalid_events AS " + invalid_events)
    con.execute("""
        CREATE TEMP TABLE observed AS
        SELECT b.symbol, b.trade_date, b.open, b.close, b.volume, b.amount, b.security_type,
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
          AND NOT EXISTS (SELECT 1 FROM invalid_events r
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
        changes.append((symbol, day, format(factors[symbol], "f")))
    if changes:
        # Bind columns once. Fixed-point text avoids exponent conversion in
        # DuckDB and leaves the running multiplier unrounded between events.
        symbols, dates, multipliers = zip(*changes, strict=True)
        con.execute(
            "INSERT INTO adjustments SELECT unnest(?), unnest(?), unnest(?)::DECIMAL(24,14)",
            [symbols, dates, multipliers],
        )
    con.execute("""
        CREATE TEMP TABLE base AS
        SELECT b.symbol, b.trade_date, b.security_type, b.volume, b.amount, b.segment,
               CAST(b.close AS DECIMAL(14,4)) * coalesce(a.multiplier, 1) AS close
        FROM observed b ASOF LEFT JOIN adjustments a
          ON b.symbol=a.symbol AND b.trade_date>=a.effective
    """)
    if include_label_bars:
        # Retain the same eligible rows, segments and ex-date multipliers for
        # open-based research targets. Turnover is only used for post-fill audits.
        con.execute("""
            CREATE TEMP TABLE label_bars AS
            SELECT b.symbol, b.trade_date, s.seq, b.segment, b.amount,
                   CAST(b.open AS DECIMAL(14,4)) * coalesce(a.multiplier, 1) AS adjusted_open
            FROM observed b JOIN sessions s USING (trade_date)
            ASOF LEFT JOIN adjustments a
              ON b.symbol=a.symbol AND b.trade_date>=a.effective
        """)
    con.execute("DROP TABLE observed")
    con.execute(_metrics_sql(list(KNOWN_FACTORS), continuous=True, ordered_market=ordered_market))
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


def _training_return(target: str, base: str) -> str:
    # DuckDB '/' promotes DECIMAL to DOUBLE. Use exact text at the UDF boundary
    # to avoid per-row Decimal marshalling and retain the selector's return ties.
    return format(Decimal(target) / Decimal(base) - 1, "f")


def daily_ics(con: duckdb.DuckDBPyConnection, start: date, end: date, horizon: int = 1):
    """Compute each calendar pair once. Target prices are never a pool filter.

    ``horizon`` shifts the forward-return target to ``seq + horizon`` so the
    IC evaluation horizon can match the holding period (training_ic_v2).
    """
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    con.create_function("training_return", _training_return)
    try:
        con.execute(
            f"""
            CREATE TEMP TABLE pairs AS
            SELECT p.trade_date, {", ".join(f"p.{name}" for name in KNOWN_FACTORS)},
                   training_return(n.close::VARCHAR, p.close::VARCHAR)::DECIMAL(38,30)
                       AS forward_return
            FROM panel p JOIN panel n ON n.symbol=p.symbol AND n.seq=p.seq+{horizon}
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


def mature_ic_days(days: list[date], policy: TrainingSelectionPolicy) -> list[date]:
    """Only pair starts whose forward target has closed by this refit."""
    return days[:-policy.ic_horizon]


def select_window(
    candidates: list[FactorScoreSpec],
    evidence: dict,
    days: list[date],
    policy: TrainingSelectionPolicy | None = None,
):
    policy = policy if policy is not None else TrainingSelectionPolicy()
    signal_days = mature_ic_days(days, policy)
    ics_by_spec = {}
    ic_dates_by_spec = {}
    for spec in candidates:
        series = evidence[spec.factor_name]
        paired = [(d, series[d]) for d in signal_days if d in series]
        ic_dates_by_spec[spec] = [d for d, _ in paired]
        ics_by_spec[spec] = [ic for _, ic in paired]
    return _select_from_daily_ics(
        policy=policy,
        candidates=candidates,
        ics_by_spec=ics_by_spec,
        ic_dates_by_spec=ic_dates_by_spec,
        training_start_date=days[0],
        training_end_date=days[-1],
        training_days=len(days),
        price_source={"version": VERSION},
    )


class _RankBufferStrategy(MultiFactorStrategy):
    """Research only. Retain prior targets still in the top 2N, then fill by rank."""

    def _select_ranked(self, ranked: Sequence[str], prior_selection: set[str]) -> list[str]:
        band = ranked[: 2 * self.top_n]
        retained = [s for s in band if s in prior_selection]
        entrants = [s for s in band if s not in prior_selection]
        return (retained + entrants)[: self.top_n]


@dataclass
class SelectionPath:
    """A single target history, never shared between reset and continuous accounts."""

    rank_buffer: bool = False
    previous: set[str] = field(default_factory=set)
    signals: list[TargetWeightSignal] = field(default_factory=list)


def decisions(
    con,
    specs: list[FactorScoreSpec],
    dates: list[date],
    top_n: int,
    *,
    previous_symbols: set[str] | None = None,
    rank_buffer: bool = False,
):
    path = SelectionPath(rank_buffer, set(previous_symbols or ()))
    sizes = append_decisions(con, specs, dates, top_n, [path])
    return path.signals, sizes


def _factor_names(specs: list[FactorScoreSpec]) -> list[str]:
    names = [s.factor_name for s in specs]
    if not names or not set(names).issubset(KNOWN_FACTORS):
        raise ValueError("invalid historical factor specification")
    return names


def rank_day(con, specs: list[FactorScoreSpec], day: date, strategy: MultiFactorStrategy):
    """Score the whole signal-day cross section before any portfolio filters."""
    names = _factor_names(specs)
    rows = con.execute(
        f"SELECT symbol, {', '.join(names)} FROM panel WHERE trade_date=? ORDER BY symbol",
        [day],
    ).fetchall()
    frame = StrategyFactorFrame(
        as_of_date=day,
        rows_by_factor={
            spec: tuple(StrategyFactorObservation(r[0], day, r[i]) for r in rows
                        if r[i] is not None)
            for i, spec in enumerate(specs, 1)
        },
    )
    ranking = strategy._rank_frame(frame, {r[0]: "stock" for r in rows})
    if not ranking.scores:
        raise ValueError(f"empty decision pool on {day}")
    return ranking


def append_decisions(
    con,
    specs: list[FactorScoreSpec],
    dates: list[date],
    top_n: int,
    paths: Sequence[SelectionPath],
) -> list[int]:
    """Rank once per date. Only selection and exits depend on a path's prior targets."""
    plain = MultiFactorStrategy(top_n=top_n, allowed_security_types={"stock"})
    buffered = _RankBufferStrategy(top_n=top_n, allowed_security_types={"stock"})
    if not dates:
        _factor_names(specs)
    sizes = []
    for day in dates:
        ranking = rank_day(con, specs, day, plain)
        sizes.append(len(ranking.scores))
        for path in paths:
            strategy = buffered if path.rank_buffer else plain
            decision = strategy._decide_ranked(ranking, path.previous)
            path.signals.extend(decision.signals)
            path.previous = {s.symbol for s in decision.signals if s.target_weight > 0}
    return sizes
