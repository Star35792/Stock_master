"""Event-study diagnostic for short-horizon volume-price breakout signals.

Read-only research: no database writes, no default-strategy changes, stdout
only. Pre-registered hypotheses, filters, sample split and cost scenarios are
part of the report so later readers can check for data snooping.

Research hypotheses (pre-registered before looking at results):
- H1: adding heavy-volume confirmation (vol ratio > 1.5 / 2.0) improves the
  20-session excess return of a 20-day-high breakout signal. Direction was
  left open; the reference literature reports the opposite.
- H2: light-volume breakouts (vol ratio 1.0-1.5) carry a positive excess
  increment over the unrestricted breakout baseline.
- H3: ranking daily breakout candidates by breakout strength (close vs prior
  20-session max close) beats ranking by volume ratio.

All results are research_only diagnostics, not execution-eligible evidence.
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from hashlib import sha256
from pathlib import Path
from statistics import mean, stdev

from app.config.settings import source_code_version
from app.repositories.warm_layer import WarmLayerStore

BREAKOUT_WINDOWS = (20, 55)
HORIZONS = (5, 20)
COSTS_BPS = (0, 25, 50)
MIN_RAW_CLOSE = 3
LIQUIDITY_SESSIONS = 20
MIN_DAILY_AMOUNT = 50_000_000
HOLDOUT_SHARE = 0.3
# Cells for monthly-clustered significance (explicit conditions).
MONTHLY_T_CELLS = (
    ("breakout20_all", "breakout20"),
    ("breakout20_light", "breakout20 AND vol_bucket = '1.0-1.5'"),
    ("breakout20_heavy2", "breakout20 AND vol_bucket = '2.0-3.0'"),
    ("breakout20_heavy3", "breakout20 AND vol_bucket = '>3.0'"),
    ("no_breakout_all", "NOT breakout20"),
)

_PANEL_SQL = """
CREATE OR REPLACE TEMP TABLE signal_base AS
WITH px AS (
    SELECT b.symbol, b.trade_date, b.volume, b.amount, b.close AS raw_close,
           b.pre_close, p.open AS qfq_open, p.high AS qfq_high, p.low AS qfq_low,
           p.close AS qfq_close, p.qfq_factor,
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
SELECT symbol, trade_date, raw_close, qfq_open, qfq_close, qfq_factor, volume,
       amount, pre_close, special_treatment_status,
       count(*) OVER w20 AS n20,
       max(qfq_close) OVER w20 AS prior20_max_close,
       avg(volume) OVER w20 AS prior20_avg_volume,
       sum(amount) OVER w20 AS prior20_amount,
       count(*) OVER w55 AS n55,
       max(qfq_close) OVER w55 AS prior55_max_close,
       lead(qfq_open, 1) OVER wseq AS entry_qfq_open,
       lead(qfq_high, 1) OVER wseq AS entry_qfq_high,
       lead(qfq_low, 1) OVER wseq AS entry_qfq_low,
       lead(qfq_factor, 1) OVER wseq AS entry_qfq_factor,
       lead(pre_close, 1) OVER wseq AS entry_pre_close,
       lead(raw_close, 1) OVER wseq AS entry_prev_raw_close,
       lead(trade_date, 1) OVER wseq AS entry_date,
       lead(qfq_close, 5) OVER wseq AS exit5_close,
       lead(qfq_close, 20) OVER wseq AS exit20_close
FROM px
WINDOW
    w20 AS (PARTITION BY symbol ORDER BY trade_date
            ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING),
    w55 AS (PARTITION BY symbol ORDER BY trade_date
            ROWS BETWEEN 55 PRECEDING AND 1 PRECEDING),
    wseq AS (PARTITION BY symbol ORDER BY trade_date
             ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)
"""

_SIGNAL_SQL = """
CREATE OR REPLACE TEMP TABLE signal_row AS
SELECT *,
       qfq_close / prior20_max_close - 1 AS breakout_strength20,
       volume / prior20_avg_volume AS volume_ratio,
       qfq_close > prior20_max_close AS breakout20,
       qfq_close > prior55_max_close AS breakout55,
       entry_qfq_open / entry_qfq_factor AS entry_raw_open,
       coalesce(entry_pre_close, entry_prev_raw_close) AS entry_limit_base,
       exit5_close / entry_qfq_open - 1 AS ret5,
       exit20_close / entry_qfq_open - 1 AS ret20,
       CASE
           WHEN volume / prior20_avg_volume < 1.0 THEN '<1.0'
           WHEN volume / prior20_avg_volume < 1.5 THEN '1.0-1.5'
           WHEN volume / prior20_avg_volume < 2.0 THEN '1.5-2.0'
           WHEN volume / prior20_avg_volume < 3.0 THEN '2.0-3.0'
           ELSE '>3.0'
       END AS vol_bucket,
       exit5_close / entry_qfq_open - 1 >= 0 AS win5,
       exit20_close / entry_qfq_open - 1 >= 0 AS win20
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
           entry_qfq_high = entry_qfq_low AS entry_blocked
    FROM signal_row s
    WHERE (ret5 IS NOT NULL OR ret20 IS NOT NULL)
) WHERE NOT entry_blocked
"""

_BENCH_SQL = """
CREATE OR REPLACE TEMP TABLE bench AS
SELECT entry_date, avg(ret5) AS bench5, avg(ret20) AS bench20,
       count(*) AS bench_n
FROM signal_tradable
WHERE ret5 IS NOT NULL OR ret20 IS NOT NULL
GROUP BY entry_date
"""

def _bucket_rows(connection, condition: str, window: int) -> list[dict]:
    """Aggregate one breakout-window cell grid for one horizon set.

    Mean/excess come from per-entry-date means joined to the same-day equal-
    weight benchmark; median and win rate come from a direct grouped query.
    """
    rows = connection.execute(
        f"""
        SELECT s.vol_bucket, s.breakout20,
               count_if(s.ret5 IS NOT NULL) AS n5,
               avg(s.ret5) AS mean5,
               count_if(s.ret20 IS NOT NULL) AS n20,
               avg(s.ret20) AS mean20
        FROM signal_tradable AS s JOIN bench AS b USING (entry_date)
        WHERE {condition}
        GROUP BY s.vol_bucket, s.breakout20
        """,
    ).fetchall()
    shape = connection.execute(
        f"""
        SELECT vol_bucket, breakout20,
               median(ret5) AS median5, avg(cast(win5 AS INT)) AS win5,
               median(ret20) AS median20, avg(cast(win20 AS INT)) AS win20
        FROM signal_tradable
        WHERE {condition}
        GROUP BY vol_bucket, breakout20
        """,
    ).fetchall()
    shape_map = {(str(vb), bool(bk)): (md5, w5, md20, w20)
                 for vb, bk, md5, w5, md20, w20 in shape}
    aggregated: dict[tuple, dict] = {}
    for vol_bucket, breakout, n5, mean5, n20, mean20 in rows:
        key = (str(vol_bucket), bool(breakout))
        cell = aggregated.setdefault(key, {"n5": 0, "n20": 0, "sum5": 0.0, "sum20": 0.0,
                                           "sum_ex5": 0.0, "sum_ex20": 0.0})
        cell["n5"] += int(n5)
        cell["n20"] += int(n20)
        if mean5 is not None:
            cell["sum5"] += float(mean5) * int(n5)
        if mean20 is not None:
            cell["sum20"] += float(mean20) * int(n20)
    # Excess needs per-date weighting, so run a second per-date pass.
    per_date = connection.execute(
        f"""
        SELECT s.vol_bucket, s.breakout20, b.bench5, b.bench20,
               count_if(s.ret5 IS NOT NULL) AS n5,
               avg(s.ret5) AS mean5,
               count_if(s.ret20 IS NOT NULL) AS n20,
               avg(s.ret20) AS mean20
        FROM signal_tradable AS s JOIN bench AS b USING (entry_date)
        WHERE {condition}
        GROUP BY s.entry_date, b.bench5, b.bench20, s.vol_bucket, s.breakout20
        """,
    ).fetchall()
    for vol_bucket, breakout, bench5, bench20, n5, mean5, n20, mean20 in per_date:
        key = (str(vol_bucket), bool(breakout))
        cell = aggregated[key]
        if mean5 is not None:
            cell["sum_ex5"] += (float(mean5) - float(bench5)) * int(n5)
        if mean20 is not None:
            cell["sum_ex20"] += (float(mean20) - float(bench20)) * int(n20)
    return _finalize(aggregated, shape_map, condition, window)


def _finalize(aggregated: dict, shape_map: dict, condition: str, window: int) -> list[dict]:
    out = []
    for (vol_bucket, breakout), cell in sorted(
        aggregated.items(), key=lambda kv: (kv[0][0] or "", kv[0][1]),
    ):
        n5, n20 = cell["n5"], cell["n20"]
        if n5 == 0 and n20 == 0:
            continue
        median5, win5, median20, win20 = shape_map.get((vol_bucket, breakout), (None,) * 4)
        row = {
            "window": window, "breakout": breakout, "vol_bucket": vol_bucket,
            "condition": condition, "n5": n5, "n20": n20,
            "mean5": cell["sum5"] / n5 if n5 else None,
            "median5": _f(median5), "win5": _f(win5),
            "mean20": cell["sum20"] / n20 if n20 else None,
            "median20": _f(median20), "win20": _f(win20),
            "excess5": cell["sum_ex5"] / n5 if n5 else None,
            "excess20": cell["sum_ex20"] / n20 if n20 else None,
        }
        for cost_bps in COSTS_BPS:
            cost = cost_bps / 10_000
            row[f"net5_{cost_bps}bp"] = row["mean5"] - cost if row["mean5"] is not None else None
            row[f"net20_{cost_bps}bp"] = row["mean20"] - cost if row["mean20"] is not None else None
        out.append(row)
    return out


def _monthly_cluster_t(connection, condition: str) -> dict:
    rows = connection.execute(
        f"""
        WITH cell AS (
            SELECT date_trunc('month', s.entry_date) AS month,
                   avg(s.ret5) AS m5, avg(s.ret20) AS m20
            FROM signal_tradable AS s
            WHERE {condition}
            GROUP BY month
        ), bm AS (
            SELECT date_trunc('month', entry_date) AS month,
                   avg(bench5) AS bench5, avg(bench20) AS bench20
            FROM bench GROUP BY month
        )
        SELECT cell.month, cell.m5 - bm.bench5, cell.m20 - bm.bench20
        FROM cell JOIN bm USING (month) ORDER BY cell.month
        """,
    ).fetchall()
    ex5 = [float(r[1]) for r in rows if r[1] is not None]
    ex20 = [float(r[2]) for r in rows if r[2] is not None]

    def t_of(values: list[float]) -> dict | None:
        if len(values) < 6:
            return None
        m, sd = mean(values), stdev(values)
        if sd == 0:
            return None
        return {"months": len(values), "mean_monthly_excess": m,
                "t": m / (sd / len(values) ** 0.5)}

    return {"condition": condition, "horizon5": t_of(ex5), "horizon20": t_of(ex20)}


def _yearly_breakdown(connection, condition: str) -> list[dict]:
    rows = connection.execute(
        f"""
        WITH cell AS (
            SELECT year(s.entry_date) AS yr, avg(s.ret5) AS m5, avg(s.ret20) AS m20,
                   count_if(s.ret5 IS NOT NULL) AS n5,
                   count_if(s.ret20 IS NOT NULL) AS n20
            FROM signal_tradable AS s JOIN bench AS b USING (entry_date)
            WHERE {condition} GROUP BY yr
        ), bm AS (
            SELECT year(entry_date) AS yr, avg(bench5) AS b5, avg(bench20) AS b20
            FROM bench GROUP BY yr
        )
        SELECT yr, n5, m5, m5 - b5, n20, m20, m20 - b20
        FROM cell JOIN bm USING (yr) ORDER BY yr
        """,
    ).fetchall()
    return [{"year": r[0], "n5": int(r[1]), "mean5": _f(r[2]), "excess5": _f(r[3]),
             "n20": int(r[4]), "mean20": _f(r[5]), "excess20": _f(r[6])} for r in rows]


def _top1_arms(connection) -> dict:
    rows = connection.execute(
        """
        WITH pool AS (
            SELECT s.symbol, s.entry_date, s.breakout_strength20, s.volume_ratio,
                   s.ret5, s.ret20, b.bench5, b.bench20
            FROM signal_tradable s JOIN bench b USING (entry_date)
            WHERE s.breakout20 AND s.ret20 IS NOT NULL
        ),
        ranked AS (
            SELECT *,
                   row_number() OVER (PARTITION BY entry_date
                                      ORDER BY breakout_strength20 DESC, symbol) AS rs,
                   row_number() OVER (PARTITION BY entry_date
                                      ORDER BY volume_ratio DESC, symbol) AS rv
            FROM pool
        )
        SELECT 'strength' AS arm, entry_date, ret5, ret20, bench5, bench20 FROM ranked WHERE rs = 1
        UNION ALL
        SELECT 'volume' AS arm, entry_date, ret5, ret20, bench5, bench20 FROM ranked WHERE rv = 1
        """
    ).fetchall()
    arms: dict[str, dict] = {}
    for arm, _, ret5, ret20, bench5, bench20 in rows:
        cell = arms.setdefault(arm, {"n": 0, "sum5": 0.0, "sum20": 0.0,
                                     "sum_ex5": 0.0, "sum_ex20": 0.0})
        cell["n"] += 1
        cell["sum5"] += float(ret5)
        cell["sum20"] += float(ret20)
        cell["sum_ex5"] += float(ret5) - float(bench5)
        cell["sum_ex20"] += float(ret20) - float(bench20)
    return {arm: {"n": c["n"], "mean5": c["sum5"] / c["n"], "mean20": c["sum20"] / c["n"],
                  "excess5": c["sum_ex5"] / c["n"], "excess20": c["sum_ex20"] / c["n"]}
            for arm, c in arms.items()}


def _f(value) -> float | None:
    return None if value is None else float(value)


def run_study(connection, start_date: date, end_date: date) -> dict:
    coverage = connection.execute(
        "SELECT min(trade_date), max(trade_date), count(DISTINCT trade_date), "
        "count(DISTINCT symbol) FROM market.daily_bar "
        "WHERE security_type = 'stock' AND quality_status = 'trusted'",
    ).fetchone()
    qfq_range = connection.execute(
        "SELECT min(trade_date), max(trade_date) FROM market.prices_qfq "
        "WHERE security_type = 'stock'",
    ).fetchone()

    connection.execute(_PANEL_SQL.format(start_date=start_date, end_date=end_date))
    connection.execute(_SIGNAL_SQL.format(
        min_total_amount=MIN_DAILY_AMOUNT * LIQUIDITY_SESSIONS, min_raw_close=MIN_RAW_CLOSE))
    connection.execute(_TRADABLE_SQL)
    connection.execute(_BENCH_SQL)

    counts = connection.execute(
        """
        SELECT (SELECT count(*) FROM signal_row),
               (SELECT count(*) FROM signal_row WHERE NOT coalesce(ret20 IS NOT NULL, false)),
               (SELECT count(*) FROM signal_row WHERE entry_qfq_high = entry_qfq_low),
               (SELECT count(*) FROM signal_tradable),
               (SELECT count(DISTINCT entry_date) FROM signal_tradable),
               (SELECT count(DISTINCT symbol) FROM signal_tradable),
               (SELECT count(*) FROM signal_tradable WHERE breakout20),
               (SELECT count(*) FROM signal_tradable WHERE breakout55)
        """
    ).fetchone()

    split_date = connection.execute(
        """
        WITH days AS (SELECT DISTINCT entry_date FROM signal_tradable ORDER BY entry_date),
             ranked AS (SELECT entry_date, row_number() OVER (ORDER BY entry_date) AS rn,
                        count(*) OVER () AS total FROM days)
        SELECT min(entry_date) FROM ranked WHERE rn > floor(total * (1 - ?))
        """,
        [HOLDOUT_SHARE],
    ).fetchone()[0]

    conditions = {
        "breakout20": "breakout20",
        "breakout55": "breakout55",
        "all_rows": "TRUE",
    }
    grid20 = _bucket_rows(connection, conditions["breakout20"], 20)
    grid55 = _bucket_rows(connection, conditions["breakout55"], 55)
    grid_all = _bucket_rows(connection, conditions["all_rows"], 20)

    split_grid = {}
    for label, cmp_op in (("exploration", "<"), ("holdout", ">=")):
        split_grid[label] = _bucket_rows(
            connection, f"breakout20 AND entry_date {cmp_op} DATE '{split_date}'", 20)

    monthly_t = [_monthly_cluster_t(connection, cond) for _, cond in MONTHLY_T_CELLS]

    return {
        "release_coverage": {
            "trusted_daily_bar": {"first": str(coverage[0]), "last": str(coverage[1]),
                                  "sessions": int(coverage[2]), "symbols": int(coverage[3])},
            "prices_qfq": {"first": str(qfq_range[0]), "last": str(qfq_range[1])},
        },
        "study_window": {"start": str(start_date), "end": str(end_date)},
        "signal_counts": {
            "signal_rows": int(counts[0]),
            "rows_without_forward20": int(counts[1]),
            "entry_blocked_limit_up": int(counts[2]),
            "tradable_rows": int(counts[3]),
            "entry_dates": int(counts[4]),
            "symbols": int(counts[5]),
            "breakout20_rows": int(counts[6]),
            "breakout55_rows": int(counts[7]),
        },
        "holdout_split_date": str(split_date),
        "grid_breakout20": grid20,
        "grid_breakout55": grid55,
        "grid_all_rows": grid_all,
        "split_grid_breakout20": split_grid,
        "monthly_cluster_t": monthly_t,
        "yearly_breakout20": _yearly_breakdown(connection, "breakout20"),
        "yearly_breakout20_light": _yearly_breakdown(
            connection, "breakout20 AND vol_bucket = '1.0-1.5'"),
        "top1_arms": _top1_arms(connection),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag")
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2016, 10, 26))
    parser.add_argument("--end-date", type=date.fromisoformat, default=date(2026, 12, 30))
    args = parser.parse_args()

    root = WarmLayerStore()
    release_tag = args.release_tag or root.base_release_tag
    with root.connect(release_tag=release_tag, read_only=True) as connection:
        report = run_study(connection, args.start_date, args.end_date)
    report.update({
        "scenario_only": True,
        "research_only": True,
        "execution_eligible": False,
        "release_tag": release_tag,
        "pre_registered": {
            "hypotheses": [
                "H1: heavy-volume confirmation (vol ratio > 1.5/2.0) "
                "improves 20-session excess of breakout20",
                "H2: light-volume breakouts (vol ratio 1.0-1.5) add positive "
                "excess over breakout20 baseline",
                "H3: daily top-1 by breakout strength beats daily top-1 by volume ratio",
            ],
            "entry": "signal at close T, buy at next trusted session open; "
                     "entries whose session is a one-word board (entry high = "
                     "entry low) are unbuyable and excluded from main stats; "
                     "entries opening at/above the derived 10% limit are "
                     "counted separately but kept",
            "exit": "close of T+5 / T+20 trusted sessions of the same symbol",
            "excess": "signal return minus equal-weight mean of the same "
                      "eligibility pool entering the same day",
            "costs_bps_round_trip": list(COSTS_BPS),
            "filters": [
                "SH/SZ main board only (600/601/603/605/000/001/002/003)",
                f"signal-day raw close >= {MIN_RAW_CLOSE}",
                "known non-normal special_treatment_status excluded; the "
                "stored status is largely NULL before late 2026, so "
                "historical ST membership is unverified (known P1 caveat)",
                f"prior {LIQUIDITY_SESSIONS} trusted sessions complete, "
                f"total amount >= {MIN_DAILY_AMOUNT * LIQUIDITY_SESSIONS:,}",
                "entry day has a trusted bar and opens below the 10% limit "
                "price derived from the entry-day pre_close (or the "
                "signal-day close when pre_close is missing)",
            ],
            "split": f"holdout = last {HOLDOUT_SHARE:.0%} of entry dates (looked at once)",
            "significance": "monthly clustered paired t on equal-weight excess "
                            "(signals within a month share market moves)",
        },
        "limitations": [
            "Global qfq prices and historical ST/suspension status carry the "
            "known P1 point-in-time caveats recorded in "
            "aiDoc/research/20261121-1354.",
            "One-word-board exclusion (entry high = entry low) is robust to "
            "the ST 5% band; the 10% open-at-limit count uses entry-day "
            "pre_close when stored, else the signal-day close, so corporate "
            "actions between the two days may distort it.",
            "LEAD skips suspended sessions, so exits use the symbol's next "
            "trusted sessions rather than calendar sessions.",
            "Monthly clustering does not remove parameter-snooping risk; "
            "only H1-H3 were tested here.",
            "research_only: no qualification gate, no T2 review, no strategy "
            "or default changes.",
        ],
        "code_version": source_code_version(),
        "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
    })
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
