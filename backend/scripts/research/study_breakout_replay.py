"""Portfolio-level replay of the only positive-excess breakout condition set.

Read-only research, stdout only, research_only. Companion to the event
study (20270101-1741) and mechanism diagnostics (20270101-1808). The
mechanism study found exactly one combination with positive 20-session
excess: index above MA20 + mild volume (1.0-1.5x or <1.0x) + mild
breakout strength. This script replays it as a portfolio:

- each entry date, rank candidates and take the top N (mild strength
  first for the combo arms, strongest first for the chase contrast arm);
- buy at the next open, hold 20 symbol sessions, mark daily;
- per-position stats by exploration/holdout split, slot-chained
  cumulative return, daily-marked cumulative/max drawdown/exposure;
- arms: combo_mild, combo_light, chase_strong (contrast), plus an
  all-eligible pool benchmark (slot accounting) and CSI 300 buy-hold;
- recent_picks lists the latest entry dates and qualifying symbols.

research_only: not execution-eligible evidence.
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.config.settings import source_code_version
from app.repositories.warm_layer import WarmLayerStore

TOP_N = 5
HOLDOUT_SHARE = 0.3
COSTS_BPS = (25, 50)
HOLD_SESSIONS = 20
INDEX_SYMBOL = "000300.SH"
MIN_RAW_CLOSE = 3
LIQUIDITY_SESSIONS = 20
MIN_DAILY_AMOUNT = 50_000_000
RECENT_PICK_DATES = 10

ARMS = (
    ("combo_mild", "breakout20 AND vol_bucket = '1.0-1.5' AND index_above_ma20",
     "breakout_strength20 ASC, symbol"),
    ("combo_light", "breakout20 AND vol_bucket IN ('<1.0', '1.0-1.5') AND index_above_ma20",
     "breakout_strength20 ASC, symbol"),
    ("chase_strong", "breakout20", "breakout_strength20 DESC, symbol"),
)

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
       avg(qfq_close) OVER ma20 AS ma20,
       avg(qfq_close) OVER ma60 AS ma60,
       lead(qfq_open, 1) OVER wseq AS entry_qfq_open,
       lead(trade_date, 1) OVER wseq AS entry_date,
       lead(qfq_close, 20) OVER wseq AS exit20_close,
       lead(trade_date, 20) OVER wseq AS exit20_date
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
    SELECT *, entry_qfq_open >= qfq_close * 1.095 AS entry_blocked
    FROM signal_row s
    WHERE exit20_close IS NOT NULL AND exit20_date IS NOT NULL
) WHERE NOT entry_blocked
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

_REGIME_JOIN_SQL = """
CREATE OR REPLACE TEMP TABLE signal_regime AS
SELECT s.*, (i.close > i.ma20) AS index_above_ma20
FROM signal_tradable s
JOIN index_regime i ON i.trade_date = s.trade_date AND i.n20 = 20
"""

_HOLDINGS_SQL = """
CREATE OR REPLACE TEMP TABLE holdings AS
SELECT entry_date, exit20_date AS exit_date, symbol, entry_qfq_open, ret20
FROM (
    SELECT entry_date, exit20_date, symbol, entry_qfq_open,
           exit20_close / entry_qfq_open - 1 AS ret20,
           row_number() OVER (PARTITION BY entry_date
                              ORDER BY {rank_expr}) AS rk
    FROM signal_regime
    WHERE {pool_cond}
) WHERE rk <= {top_n}
"""

_MARKED_SQL = """
SELECT h.entry_date, h.symbol, p.trade_date, p.qfq_close AS close
FROM holdings h
JOIN signal_base p
  ON p.symbol = h.symbol
 AND p.trade_date BETWEEN h.entry_date AND h.exit_date
ORDER BY h.entry_date, h.symbol, p.trade_date
"""

_POOL_DAY_SQL = """
SELECT entry_date, avg(ret20) AS mean_ret20, count(*) AS n
FROM (
    SELECT entry_date, exit20_close / entry_qfq_open - 1 AS ret20
    FROM signal_regime
) WHERE ret20 IS NOT NULL
GROUP BY entry_date ORDER BY entry_date
"""


def _run_arm(connection, name: str, pool_cond: str, rank_expr: str, top_n: int):
    connection.execute(_HOLDINGS_SQL.format(
        pool_cond=pool_cond, rank_expr=rank_expr, top_n=top_n))
    rows = connection.execute(
        "SELECT entry_date, exit_date, symbol, entry_qfq_open, ret20 "
        "FROM holdings ORDER BY entry_date, symbol",
    ).fetchall()
    marked = connection.execute(_MARKED_SQL).fetchall()
    return rows, marked


def _pos_stats(rows: list[tuple], split_date: date) -> dict:
    out = {}
    segments = (
        ("exploration", [r for r in rows if r[0] < split_date]),
        ("holdout", [r for r in rows if r[0] >= split_date]),
        ("full", rows),
    )
    for label, seg in segments:
        rets = [float(r[4]) for r in seg]
        if not rets:
            out[label] = {"n": 0}
            continue
        mean = sum(rets) / len(rets)
        entry = {
            "n": len(rets), "mean20": mean,
            "median20": statistics.median(rets),
            "win20": sum(1 for r in rets if r >= 0) / len(rets),
        }
        for cost in COSTS_BPS:
            entry[f"net_mean20_{cost}bp"] = mean - cost / 10_000
        out[label] = entry
    return out


def _slot_chain(rows: list[tuple], cost_bps: int = 0) -> float:
    by_day: dict[date, list[float]] = {}
    for r in rows:
        by_day.setdefault(r[0], []).append(float(r[4]))
    equity = 1.0
    for d in sorted(by_day):
        mean = sum(by_day[d]) / len(by_day[d]) - cost_bps / 10_000
        equity *= 1 + mean / HOLD_SESSIONS
    return equity - 1


def _marked_stats(rows: list[tuple], marked: list[tuple], calendar_days: int) -> dict:
    opens = {(r[0], r[2]): float(r[3]) for r in rows}
    series: dict[date, list[float]] = {}
    current: dict[tuple, float] = {}
    for entry_date, symbol, d, close in marked:
        key = (entry_date, symbol)
        prev = current.get(key, opens[key])
        series.setdefault(d, []).append(float(close) / prev - 1)
        current[key] = float(close)
    dates = sorted(series)
    equity, peak, mdd, exposed = 1.0, 1.0, 0.0, 0
    for d in dates:
        rs = series[d]
        r = sum(rs) / len(rs)
        exposed += 1
        equity *= 1 + r
        peak = max(peak, equity)
        mdd = max(mdd, 1 - equity / peak)
    return {
        "cumulative": equity - 1, "max_drawdown": mdd,
        "exposure_share": exposed / calendar_days if calendar_days else None,
        "marked_days": len(dates),
    }


def _pctl(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(q * (len(s) - 1)))]


def _pool_stats(connection, split_date: date) -> dict:
    day_rows = connection.execute(_POOL_DAY_SQL).fetchall()
    return {
        "days_with_signals": len(day_rows),
        "positions_total": int(sum(int(r[2]) for r in day_rows)),
        "slot_cum_gross": _slot_chain([(r[0], 0, 0, 0, r[1]) for r in day_rows]),
        "slot_cum_net25bp": _slot_chain([(r[0], 0, 0, 0, r[1]) for r in day_rows], 25),
        "exploration_mean_ret20": statistics.mean(
            [float(r[1]) for r in day_rows if r[0] < split_date]),
        "holdout_mean_ret20": statistics.mean(
            [float(r[1]) for r in day_rows if r[0] >= split_date]),
        "mean_daily_positions": statistics.mean([float(r[2]) for r in day_rows]),
    }


def _index_stats(connection, lo: date, hi: date) -> dict:
    rows = connection.execute(
        "SELECT trade_date, close FROM index_regime WHERE n20 = 20 "
        "ORDER BY trade_date",
    ).fetchall()
    sel = [(d, float(c)) for d, c in rows if lo <= d <= hi]
    equity, peak, mdd = 1.0, 1.0, 0.0
    for (_, c), (_, prev) in zip(sel[1:], sel[:-1], strict=False):
        equity *= c / prev
        peak = max(peak, equity)
        mdd = max(mdd, 1 - equity / peak)
    return {"cumulative": equity - 1, "max_drawdown": mdd,
            "start": str(sel[0][0]), "end": str(sel[-1][0]),
            "symbol": INDEX_SYMBOL}


def run_replay(connection, top_n: int, start_date: date, end_date: date) -> dict:
    connection.execute(_PANEL_SQL.format(start_date=start_date, end_date=end_date))
    connection.execute(_SIGNAL_SQL.format(
        min_total_amount=MIN_DAILY_AMOUNT * LIQUIDITY_SESSIONS,
        min_raw_close=MIN_RAW_CLOSE))
    connection.execute(_TRADABLE_SQL)
    connection.execute(_REGIME_SQL.format(index_symbol=INDEX_SYMBOL))
    connection.execute(_REGIME_JOIN_SQL)

    regime_days = connection.execute(
        "SELECT count(*), count_if(index_above_ma20) FROM ("
        "  SELECT DISTINCT trade_date, index_above_ma20 FROM signal_regime)",
    ).fetchone()
    counts = connection.execute(
        "SELECT count(*), count_if(breakout20), count(DISTINCT entry_date) "
        "FROM signal_regime",
    ).fetchone()

    all_days = sorted({r[0] for r in connection.execute(_POOL_DAY_SQL).fetchall()})
    split_date = all_days[int(len(all_days) * HOLDOUT_SHARE)]

    arms_raw: dict[str, tuple[list[tuple], list[tuple]]] = {}
    cand_by_arm: dict[str, list[float]] = {}
    recent_picks = None
    all_arm_rows: list[tuple] = []
    for name, pool_cond, rank_expr in ARMS:
        rows, marked = _run_arm(connection, name, pool_cond, rank_expr, top_n)
        all_arm_rows.extend(rows)
        arms_raw[name] = (rows, marked)
        cand = connection.execute(
            f"SELECT entry_date, count(*) FROM signal_regime "
            f"WHERE {pool_cond} GROUP BY entry_date ORDER BY entry_date",
        ).fetchall()
        cand_by_arm[name] = [float(r[1]) for r in cand]
        if name == "combo_mild":
            by_day: dict[date, list[str]] = {}
            for r in rows:
                by_day.setdefault(r[0], []).append(r[2])
            latest = sorted(by_day)[-RECENT_PICK_DATES:]
            recent_picks = [
                {"entry_date": str(d), "symbols": sorted(by_day[d])} for d in latest
            ]

    lo = min(all_days)
    hi = max(r[1] for r in all_arm_rows)
    calendar_days = connection.execute(
        "SELECT count(*) FROM index_regime WHERE n20 = 20 "
        "AND trade_date BETWEEN ? AND ?",
        [lo, hi],
    ).fetchone()[0]

    arms_out = {}
    for name, _, _ in ARMS:
        rows, marked = arms_raw[name]
        cand_counts = cand_by_arm[name]
        arms_out[name] = {
            "positions": len(rows),
            "entry_dates_with_picks": len({r[0] for r in rows}),
            "candidate_day_counts": {
                "mean": statistics.mean(cand_counts) if cand_counts else None,
                "median": statistics.median(cand_counts) if cand_counts else None,
                "p90": _pctl(cand_counts, 0.9) if cand_counts else None,
                "max": max(cand_counts) if cand_counts else None,
            },
            "position_stats_by_split": _pos_stats(rows, split_date),
            "slot_cum_gross": _slot_chain(rows),
            "slot_cum_net25bp": _slot_chain(rows, 25),
            "slot_cum_net50bp": _slot_chain(rows, 50),
            "daily_marked": _marked_stats(rows, marked, int(calendar_days)),
        }

    return {
        "signal_counts": {
            "tradable_rows": int(counts[0]),
            "breakout20_rows": int(counts[1]),
            "entry_dates": int(counts[2]),
        },
        "regime_days": {
            "total": int(regime_days[0]),
            "above_ma20": int(regime_days[1]),
            "below_ma20": int(regime_days[0] - regime_days[1]),
        },
        "holdout_split_date": str(split_date),
        "top_n": top_n,
        "arms": arms_out,
        "pool_benchmark": _pool_stats(connection, split_date),
        "index_buy_hold": _index_stats(connection, lo, hi),
        "recent_picks_combo_mild": recent_picks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag")
    parser.add_argument("--start-date", type=date.fromisoformat,
                        default=date(2016, 10, 26))
    parser.add_argument("--end-date", type=date.fromisoformat,
                        default=date(2026, 12, 30))
    parser.add_argument("--top-n", type=int, default=TOP_N)
    args = parser.parse_args()

    root = WarmLayerStore()
    release_tag = args.release_tag or root.base_release_tag
    with root.connect(release_tag=release_tag, read_only=True) as connection:
        report = run_replay(connection, args.top_n, args.start_date, args.end_date)
    report.update({
        "study_window": {"start": str(args.start_date), "end": str(args.end_date)},
        "release_tag": release_tag,
        "scenario_only": True,
        "research_only": True,
        "execution_eligible": False,
        "replay_design": {
            "arms": {name: pool for name, pool, _ in ARMS},
            "ranking": {name: rank for name, _, rank in ARMS},
            "top_n": args.top_n,
            "entry": "signal at close T when index (CSI 300) is above its MA20, "
                     "buy at T+1 open; entry open >= signal close * 1.095 excluded "
                     "as unbuyable gap proxy",
            "exit": "close of the 20th symbol session after the signal date",
            "position_stats": "per-position 20-session open-to-close return, "
                              "split exploration/holdout at the last 30 percent "
                              "of pool entry dates",
            "slot_chain": "each entry date deploys 1/20 of equity into its picks; "
                          "equity compounds (1 + mean_ret/20) per entry date",
            "daily_marked": "equal-weight mean daily return of open positions, "
                            "cash on days without positions",
            "pool_benchmark": "slot chain over ALL eligible rows each day",
        },
        "limitations": [
            "Same P1 point-in-time caveats as the companion studies (global qfq, "
            "unverified historical ST membership, LEAD skips suspended sessions).",
            "Ranking within the mild pool is a design choice, not an optimized "
            "parameter; no parameter search was run.",
            "Slot chaining understates capital use on cash days; daily-marked "
            "cumulative and drawdown are the realistic figures.",
            "research_only: no qualification gate, no T2 review, no strategy or "
            "default changes; recent_picks are retrospective, not trade advice.",
        ],
        "code_version": source_code_version(),
        "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
    })
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
