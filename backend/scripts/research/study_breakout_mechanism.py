"""Mechanism diagnostics behind volume-price breakout results.

Read-only research, stdout only, research_only. Each test maps one
mechanism claimed by the reference literature to a measurable statement:

- M1 chase-exhaustion: breakout signals occur after large prior run-ups,
  so the entry price already embeds a premium.
- M2 overnight-gap erosion: gains between the signal close and the next
  open are systematically negative for breakout entries.
- M3 distribution at extreme volume: very heavy volume (>3x, >5x)
  reflects distribution, so signal-day intraday strength decays.
- M4 regime dependence: breakouts work when the index is above its MA20
  and fail below it.
- M5 strength ranking works only inside a trend-filtered pool.
- M6 short-term reversal: deep 20-session losers carry positive excess
  (the mirror image of why chasing strength loses).

Pre-registered directions follow the literature; failures are reported
as-is. research_only: not execution-eligible evidence.
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.config.settings import source_code_version
from app.repositories.warm_layer import WarmLayerStore

MIN_RAW_CLOSE = 3
LIQUIDITY_SESSIONS = 20
MIN_DAILY_AMOUNT = 50_000_000
INDEX_SYMBOL = "000300.SH"
WEAK_DRAWDOWN = -0.15

_PANEL_SQL = """
CREATE OR REPLACE TEMP TABLE signal_base AS
WITH px AS (
    SELECT b.symbol, b.trade_date, b.volume, b.amount, b.close AS raw_close,
           p.open AS qfq_open, p.close AS qfq_close, p.qfq_factor,
           b.special_treatment_status
    FROM market.daily_bar AS b
    JOIN market.prices_qfq AS p USING (symbol, trade_date)
    WHERE b.security_type = 'stock' AND b.adjust_type = 'none'
      AND b.quality_status = 'trusted' AND NOT coalesce(b.is_suspect, false)
      AND b.is_suspended = false AND b.volume > 0 AND b.amount > 0
      AND b.close > 0
      AND p.security_type = 'stock' AND p.open > 0 AND p.close > 0
      AND substr(b.symbol, 1, 3) IN ('600', '601', '603', '605', '000', '001', '002', '003')
      AND b.trade_date BETWEEN DATE '{start_date}' AND DATE '{end_date}'
)
SELECT symbol, trade_date, raw_close, qfq_open, qfq_close, volume,
       amount, special_treatment_status,
       count(*) OVER w20 AS n20,
       max(qfq_close) OVER w20 AS prior20_max_close,
       avg(volume) OVER w20 AS prior20_avg_volume,
       sum(amount) OVER w20 AS prior20_amount,
       lag(qfq_close, 20) OVER wseq AS past20_close,
       avg(qfq_close) OVER ma20 AS ma20,
       count(*) OVER ma20 AS n_ma20,
       avg(qfq_close) OVER ma60 AS ma60,
       count(*) OVER ma60 AS n_ma60,
       lead(qfq_open, 1) OVER wseq AS entry_qfq_open,
       lead(trade_date, 1) OVER wseq AS entry_date,
       lead(qfq_close, 1) OVER wseq AS next_close,
       lead(qfq_close, 5) OVER wseq AS exit5_close,
       lead(qfq_close, 20) OVER wseq AS exit20_close
FROM px
WINDOW
    w20 AS (PARTITION BY symbol ORDER BY trade_date
            ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING),
    ma20 AS (PARTITION BY symbol ORDER BY trade_date
             ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
    ma60 AS (PARTITION BY symbol ORDER BY trade_date
             ROWS BETWEEN 59 PRECEDING AND CURRENT ROW),
    wseq AS (PARTITION BY symbol ORDER BY trade_date
             ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)
"""

_SIGNAL_SQL = """
CREATE OR REPLACE TEMP TABLE signal_row AS
SELECT *,
       qfq_close > prior20_max_close AS breakout20,
       qfq_close / prior20_max_close - 1 AS breakout_strength20,
       volume / prior20_avg_volume AS volume_ratio,
       past20_close / qfq_close - 1 AS drawdown20,
       qfq_close / past20_close - 1 AS runup20,
       entry_qfq_open / qfq_close - 1 AS entry_gap,
       next_close / entry_qfq_open - 1 AS day1_intraday,
       exit20_close / qfq_close - 1 AS cc20,
       exit20_close / entry_qfq_open - 1 AS ret20,
       qfq_close > ma20 AND ma20 > ma60 AS trend_up,
       CASE
           WHEN volume / prior20_avg_volume < 1.0 THEN '<1.0'
           WHEN volume / prior20_avg_volume < 1.5 THEN '1.0-1.5'
           WHEN volume / prior20_avg_volume < 2.0 THEN '1.5-2.0'
           WHEN volume / prior20_avg_volume < 3.0 THEN '2.0-3.0'
           WHEN volume / prior20_avg_volume < 5.0 THEN '3.0-5.0'
           ELSE '>5.0'
       END AS vol_bucket
FROM signal_base
WHERE n20 = 20 AND prior20_max_close > 0 AND prior20_avg_volume > 0
  AND prior20_amount >= {min_total_amount}
  AND raw_close >= {min_raw_close}
  AND (special_treatment_status IS NULL OR special_treatment_status = 'normal')
  AND entry_date IS NOT NULL AND entry_qfq_open IS NOT NULL
"""

_TRADABLE_SQL = """
CREATE OR REPLACE TEMP TABLE signal_tradable AS
SELECT * EXCLUDE (entry_blocked)
FROM (
    SELECT *,
           entry_qfq_open >= qfq_close * 1.095 AS entry_blocked
    FROM signal_row s
    WHERE ret20 IS NOT NULL AND past20_close IS NOT NULL
) WHERE NOT entry_blocked
"""

_BENCH_SQL = """
CREATE OR REPLACE TEMP TABLE bench AS
SELECT entry_date, avg(ret20) AS bench20, avg(cc20) AS bench_cc20
FROM signal_tradable
GROUP BY entry_date
"""

_REGIME_SQL = """
CREATE OR REPLACE TEMP TABLE index_regime AS
WITH idx AS (
    SELECT trade_date, close FROM market.daily_bar
    WHERE security_type = 'index' AND symbol = '{index_symbol}'
      AND quality_status = 'trusted'
)
SELECT trade_date, close,
       avg(close) OVER (PARTITION BY NULL ORDER BY trade_date
                        ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
       count(*) OVER (PARTITION BY NULL ORDER BY trade_date
                      ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS n20
FROM idx
"""


def _agg(connection, condition: str, group_cols: str, extra_select: str = "") -> list[tuple]:
    return connection.execute(
        f"""
        SELECT {group_cols},
               count(*) AS n,
               avg(s.ret20) AS mean20,
               avg(s.ret20 - b.bench20) AS mean_ex20,
               avg(s.cc20) AS mean_cc20,
               avg(s.cc20 - b.bench_cc20) AS mean_ex_cc20,
               avg(s.entry_gap) AS mean_gap,
               median(s.entry_gap) AS median_gap,
               avg(cast(s.entry_gap < 0 AS INT)) AS low_open_freq,
               avg(s.day1_intraday) AS mean_day1
        FROM signal_tradable AS s JOIN bench AS b USING (entry_date)
        WHERE {condition}
        GROUP BY {group_cols}
        """,
    ).fetchall()


def _pack(rows: list[tuple], key_names: list[str]) -> list[dict]:
    out = []
    for row in rows:
        keys, values = row[:len(key_names)], row[len(key_names):]
        n, mean20, ex20, cc20, ex_cc20, mean_gap, med_gap, low_open, day1 = values
        out.append({
            **dict(zip(key_names, keys, strict=True)),
            "n": int(n), "mean20": _f(mean20), "excess20": _f(ex20),
            "mean_cc20": _f(cc20), "excess_cc20": _f(ex_cc20),
            "mean_gap": _f(mean_gap), "median_gap": _f(med_gap),
            "low_open_freq": _f(low_open), "mean_day1_intraday": _f(day1),
        })
    return out


def run_mechanisms(connection, start_date: date, end_date: date) -> dict:
    connection.execute(_PANEL_SQL.format(start_date=start_date, end_date=end_date))
    connection.execute(_SIGNAL_SQL.format(
        min_total_amount=MIN_DAILY_AMOUNT * LIQUIDITY_SESSIONS,
        min_raw_close=MIN_RAW_CLOSE))
    connection.execute(_TRADABLE_SQL)
    connection.execute(_BENCH_SQL)
    connection.execute(_REGIME_SQL.format(index_symbol=INDEX_SYMBOL))

    counts = connection.execute(
        "SELECT count(*), count_if(breakout20), count(DISTINCT entry_date), "
        "count(DISTINCT symbol) FROM signal_tradable",
    ).fetchone()
    index_range = connection.execute(
        "SELECT min(trade_date), max(trade_date), count(*) FROM index_regime "
        "WHERE n20 = 20",
    ).fetchone()

    # M1: prior run-up of breakout vs non-breakout rows.
    m1 = connection.execute(
        """
        SELECT breakout20, median(runup20), avg(runup20),
               median(drawdown20), count(*)
        FROM signal_tradable GROUP BY breakout20
        """,
    ).fetchall()

    # M2/M3: gap, day-1 intraday, close-close vs open-entry decomposition.
    m2 = _pack(_agg(connection, "TRUE", "breakout20, vol_bucket"),
               ["breakout20", "vol_bucket"])

    # M4: regime split via index MA20.
    connection.execute(
        """
        CREATE OR REPLACE TEMP TABLE signal_regime AS
        SELECT s.*, (i.close > i.ma20) AS index_above_ma20
        FROM signal_tradable s
        JOIN index_regime i ON i.trade_date = s.trade_date AND i.n20 = 20
        """
    )
    m4 = connection.execute(
        """
        SELECT index_above_ma20, breakout20, vol_bucket, count(*),
               avg(ret20), avg(ret20 - b.bench20)
        FROM signal_regime s JOIN bench b USING (entry_date)
        GROUP BY index_above_ma20, breakout20, vol_bucket
        """,
    ).fetchall()

    # M5: strength deciles inside vs outside the trend-filtered pool.
    m5 = {"trend_pool": [], "no_trend_pool": []}
    for label, cond in (("trend_pool", "breakout20 AND trend_up"),
                        ("no_trend_pool", "breakout20 AND NOT trend_up")):
        rows = connection.execute(
            f"""
            WITH deciled AS (
                SELECT ntile(5) OVER (ORDER BY breakout_strength20) AS quintile,
                       ret20, b.bench20
                FROM signal_tradable s JOIN bench b USING (entry_date)
                WHERE {cond}
            )
            SELECT quintile, count(*), avg(ret20), avg(ret20 - bench20),
                   avg(cast(ret20 >= 0 AS INT))
            FROM deciled GROUP BY quintile ORDER BY quintile
            """,
        ).fetchall()
        trend_share = connection.execute(
            "SELECT avg(cast(trend_up AS INT)) FROM signal_tradable WHERE breakout20",
        ).fetchone()[0]
        m5[label] = {
            "trend_up_share_of_breakouts": _f(trend_share) if label == "trend_pool" else None,
            "quintiles": [
                {"quintile": int(q), "n": int(n), "mean20": _f(m), "excess20": _f(e),
                 "win20": _f(w)} for q, n, m, e, w in rows
            ],
        }

    # M6: deep 20-session losers as the buy-weak mirror image.
    m6 = connection.execute(
        """
        SELECT drawdown20 <= ?, count(*), avg(ret20), avg(ret20 - b.bench20),
               avg(cast(ret20 - b.bench20 >= 0 AS INT))
        FROM signal_tradable s JOIN bench b USING (entry_date)
        GROUP BY 1
        """,
        [WEAK_DRAWDOWN],
    ).fetchall()

    return {
        "signal_counts": {
            "tradable_rows": int(counts[0]), "breakout20_rows": int(counts[1]),
            "entry_dates": int(counts[2]), "symbols": int(counts[3]),
        },
        "index_regime_coverage": {
            "symbol": INDEX_SYMBOL, "first": str(index_range[0]),
            "last": str(index_range[1]), "sessions_with_ma20": int(index_range[2]),
        },
        "M1_runup": [
            {"breakout20": bool(r[0]), "median_runup20": _f(r[1]),
             "mean_runup20": _f(r[2]), "median_drawdown20": _f(r[3]), "n": int(r[4])}
            for r in m1
        ],
        "M2_gap_decomposition": m2,
        "M4_regime": [
            {"index_above_ma20": bool(r[0]), "breakout20": bool(r[1]),
             "vol_bucket": r[2], "n": int(r[3]), "mean20": _f(r[4]),
             "excess20": _f(r[5])}
            for r in m4
        ],
        "M5_strength_quintiles": m5,
        "M6_buy_weak": [
            {"deep_loser": bool(r[0]), "n": int(r[1]), "mean20": _f(r[2]),
             "excess20": _f(r[3]), "win20": _f(r[4])}
            for r in m6
        ],
    }


def _f(value) -> float | None:
    return None if value is None else float(value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag")
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2016, 10, 26))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 12, 30))
    args = parser.parse_args()

    root = WarmLayerStore()
    release_tag = args.release_tag or root.base_release_tag
    with root.connect(release_tag=release_tag, read_only=True) as connection:
        report = run_mechanisms(connection, args.start_date, args.end_date)
    report.update({
        "study_window": {"start": str(args.start_date), "end": str(args.end_date)},
        "scenario_only": True,
        "research_only": True,
        "execution_eligible": False,
        "release_tag": release_tag,
        "pre_registered_mechanisms": {
            "M1": "breakout rows show materially larger prior 20-session "
                  "run-up than non-breakout rows (chase-exhaustion)",
            "M2": "signal-close to next-open gap is negative on median for "
                  "breakout entries and low-open frequency near or above 60 "
                  "percent (overnight erosion)",
            "M3": "very heavy volume buckets (3.0-5.0, >5.0) show weaker "
                  "day-1 intraday and forward returns than light buckets "
                  "(distribution)",
            "M4": "breakout excess20 is better when the index is above its "
                  "MA20 than below (regime dependence)",
            "M5": "strength ranking is monotonic increasing inside the "
                  "trend-filtered pool but not outside (explains the H3 "
                  "contradiction)",
            "M6": "deep 20-session losers (drawdown >= 15 percent) show "
                  "positive excess (short-term reversal mirror)",
        },
        "entry_blocked_rule": "entry open >= signal close * 1.095 treated as "
                              "unbuyable gap-up proxy and excluded (no "
                              "limit-price field available historically)",
        "limitations": [
            "Same P1 point-in-time caveats as the companion event study "
            "(global qfq, unverified historical ST membership).",
            "One-word-board exclusion here uses an open >= 9.5 percent gap "
            "proxy instead of stored limit prices.",
            "Regime test uses CSI 300 trusted index closes; dates without a "
            "20-session index history are dropped from M4 only.",
            "research_only: no qualification gate, no T2 review, no strategy "
            "or default changes.",
        ],
        "code_version": source_code_version(),
        "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
    })
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
