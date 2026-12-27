"""Read-only factor diagnostics for the four paired stock replay periods.

Run from backend/ with the backtest extra. No labels or controls enter training.
"""

import argparse
import json
from datetime import date

import duckdb

from app.services.training_factor_selector import InsufficientTrainingFactors
from app.strategies import MultiFactorStrategy
from scripts.factors.backfill_warm_factors import KNOWN_FACTORS
from scripts.research import (
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    stock_factor_statistics as stats,
)
from scripts.research.dynamic_stock_universe import (
    VERSION,
    build_history,
    daily_ics,
    rank_day,
    select_window,
)

PERIODS = ("early", "original", "bridge", "recent")
CLOSE_LAGS = (1, 5, 10, 20, 60)
HOLD = 20


def prepare_marks(con, dates: list[date], open_dates: list[date]):
    """Compute leads before filtering signals. Any missing panel session breaks the path."""
    leads = ", ".join(f"lead(close,{n}) OVER w AS c{n}" for n in (*CLOSE_LAGS, HOLD + 1))
    con.execute(
        f"""
        CREATE TEMP TABLE marks AS
        WITH segments AS (
            SELECT symbol, trade_date, seq, close,
                   seq-row_number() OVER (PARTITION BY symbol ORDER BY seq) AS segment
            FROM panel
        ), paths AS (
            SELECT symbol, trade_date, {leads} FROM segments
            WINDOW w AS (PARTITION BY symbol, segment ORDER BY seq)
        )
        SELECT * FROM paths WHERE trade_date IN (SELECT unnest(?))
    """,
        [dates],
    )
    # The exact same raw bar keys and ex-date multipliers used in build_history.
    con.execute(
        """
        CREATE TEMP TABLE prices AS
        SELECT p.symbol, p.seq, b.close AS raw_close,
               CAST(b.open AS DECIMAL(14,4)) * coalesce(a.multiplier,1) AS adjusted_open
        FROM panel p JOIN market.daily_bar b USING (symbol,trade_date)
        ASOF LEFT JOIN adjustments a ON p.symbol=a.symbol AND p.trade_date>=a.effective
        WHERE b.adjust_type='none' AND b.security_type='stock'
          AND b.quality_status='trusted' AND NOT coalesce(b.is_suspect,false)
          AND b.is_suspended IS FALSE AND b.close>0 AND b.open>0 AND b.volume>0 AND b.amount>0
          AND b.trade_date IN (SELECT unnest(?))
    """,
        [sorted(set(dates + open_dates))],
    )
    if con.execute("""
        SELECT 1 FROM prices GROUP BY symbol, seq HAVING count(*)>1 LIMIT 1
    """).fetchone():
        raise ValueError("ambiguous price")


def load_caps(store, dates):
    """Optional research-only sensitivity. Never substitute a current market cap."""
    with store.connect(release_tag=ref.RELEASE, attach_control=False) as warm:
        warm.execute("SET max_temp_directory_size='0B'; SET memory_limit='3GB'")
        rows = warm.execute(
            """
            SELECT trade_date,symbol,close,total_market_cap,source_name,observed_at,pit_verified
            FROM research.valuation_history
            WHERE trade_date IN (SELECT unnest(?)) AND total_market_cap>0
            ORDER BY ALL
        """,
            [dates],
        ).fetchall()
    caps = {
        (d, s): (price, cap, source, observed) for d, s, price, cap, source, observed, _ in rows
    }
    if len(caps) != len(rows):
        raise ValueError("ambiguous valuation")
    return caps, replay.digest(rows)


def match_caps(rows, day, caps):
    matched = []
    counts = dict(missing=0, price_mismatch=0, missing_source=0, matched=0)
    for symbol, _, price, *_ in rows:
        value = caps.get((day, symbol))
        if not value:
            counts["missing"] += 1
        elif value[0] != price:
            counts["price_mismatch"] += 1
        elif not value[2] or not value[3]:
            counts["missing_source"] += 1
        else:
            counts["matched"] += 1
            matched.append(value[1])
            continue
        matched.append(None)
    return stats.codes(matched), counts


def forward_returns(close, closes, entry, exit_open, remaining):
    def change(end, start):
        return end / start - 1 if end is not None and start is not None else None

    labels = {
        f"c{n}": change(c, close) for n, c in zip(CLOSE_LAGS, closes, strict=True) if n <= remaining
    }
    if remaining:
        labels["overnight"] = change(entry, close)
        labels["intraday"] = change(closes[0], entry)
    if remaining >= HOLD + 1:
        labels["open20"] = change(exit_open, entry)
    return labels


def cross_section(con, day, remaining, caps):
    rows = con.execute(
        f"""
        SELECT p.symbol, p.close, px.raw_close, h.industry,
            CASE WHEN m.c1 IS NOT NULL THEN q.adjusted_open END,
            CASE WHEN m.c21 IS NOT NULL THEN z.adjusted_open END,
            {", ".join(f"m.c{n}" for n in CLOSE_LAGS)},
            {", ".join(f"p.{name}" for name in KNOWN_FACTORS)}
        FROM panel p JOIN marks m USING (symbol, trade_date)
        LEFT JOIN prices px ON px.symbol=p.symbol AND px.seq=p.seq
        LEFT JOIN prices q ON q.symbol=p.symbol AND q.seq=p.seq+1
        LEFT JOIN prices z ON z.symbol=p.symbol AND z.seq=p.seq+21
        LEFT JOIN control.market.security_industry_history h
          ON h.symbol=p.symbol AND h.effective_from<=p.trade_date
          AND (h.effective_to IS NULL OR h.effective_to>p.trade_date)
        WHERE p.trade_date=? ORDER BY p.symbol
    """,
        [day],
    ).fetchall()
    symbols = [r[0] for r in rows]
    if not rows or len(set(symbols)) != len(rows) or any(r[2] is None for r in rows):
        raise ValueError(f"empty panel, missing raw close or ambiguous industry on {day}")
    n = 6 + len(CLOSE_LAGS)
    returns = [forward_returns(r[1], r[6:n], r[4], r[5], remaining) for r in rows]
    features = {k: stats.codes([r[n + i] for r in rows]) for i, k in enumerate(KNOWN_FACTORS)}
    labels = {k: [r[k] for r in returns] for k in returns[0]}
    industry = stats.codes([r[3] or None for r in rows])
    size, coverage = match_caps(rows, day, caps)
    return symbols, features, labels, industry, size, coverage


def diagnose_day(section, ranking, specs, previous):
    symbols, features, labels, industry, size, coverage = section
    targets = {k: stats.codes(v) for k, v in labels.items()}
    factors, picks = {}, {}
    result = dict(
        panel=len(symbols),
        cap_coverage=coverage,
        correlations=stats.pair_correlations(features),
        factors=factors,
    )
    controls = features.copy()
    if ranking is not None:
        controls["composite"] = stats.codes([ranking.scores.get(s) for s in symbols])
    if "open20" in targets:
        result["industry_style"] = stats.partial_ics(controls, targets["open20"], industry)
        result["with_size"] = stats.partial_ics(controls, targets["open20"], industry, size)

    def add(name, x, higher):
        factors[name], picks[name] = stats.observe(
            symbols,
            x,
            higher,
            labels,
            targets,
            previous.get(name),
        )

    for name, x in features.items():
        add(name, x, True)
    for spec in specs:
        add("selected/" + spec.factor_name, features[spec.factor_name], spec.higher_is_better)
    if ranking is not None:
        add("composite", controls["composite"], True)
        if picks["composite"]["top20"] != set(ranking.ranked[: stats.TOP]):
            raise ValueError("diagnostic top names differ from strategy")
        result["top_sha256"] = replay.digest(ranking.ranked[: stats.TOP])
    return result, picks


def frozen_selection(candidates, evidence, train):
    if not any(day in evidence[c.factor_name] for c in candidates for day in train[:-1]):
        raise ValueError("no training IC evidence")
    try:
        selection = select_window(candidates, evidence, train)
    except InsufficientTrainingFactors as exc:
        return [], dict(gate="exit", reason=str(exc))
    specs = selection.selected_specs
    return specs, dict(
        gate="pass",
        factors={s.factor_name: s.higher_is_better for s in specs},
        selection_sha256=replay.digest(selection.summary()),
        training_ic={s.factor_name: s.mean_rank_ic for s in selection.stats},
    )


def diagnose_period(con, store, period):
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    control = replay.control_digest(con, period.history, period.end)
    anchor = replay.reference_days(con)
    config, candidates, _ = replay.baseline(con, 94, anchor[-180:-60], anchor[-60:])
    strategy = MultiFactorStrategy(top_n=config["top_n"], allowed_security_types={"stock"})
    days = ref.period_days(con, period)
    build_history(con, break_ambiguous_actions=True)
    last_refit = ref.TRAIN + (period.sessions - 1) // ref.TEST * ref.TEST
    evidence = daily_ics(con, days[0], days[last_refit - 1])
    dates = days[ref.TRAIN :: HOLD]
    open_dates = [days[i + 1] for i in range(ref.TRAIN, len(days) - 1, HOLD)]
    prepare_marks(con, dates, open_dates)
    caps, cap_hash = load_caps(store, dates)
    windows, diagnostics, previous = [], [], {}
    for i in range(ref.TRAIN, len(days), ref.TEST):
        train, test = days[i - ref.TRAIN : i], days[i : i + ref.TEST]
        specs, info = frozen_selection(candidates, evidence, train)
        info.update(train=[train[0], train[-1]], test=[test[0], test[-1]])
        windows.append(info)
        for j in range(i, i + len(test), HOLD):
            day = days[j]
            ranking = rank_day(con, specs, day, strategy) if specs else None
            section = cross_section(con, day, len(days) - 1 - j, caps)
            row, previous = diagnose_day(section, ranking, specs, previous)
            diagnostics.append(dict(day=day, **row))
    if replay.control_digest(con, period.history, period.end) != control:
        raise ValueError("changed control inputs")
    if load_caps(store, dates)[1] != cap_hash:
        raise ValueError("changed cap inputs")
    return dict(
        control_sha256=control,
        sessions_sha256=replay.digest(days),
        cap_sha256=cap_hash,
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        diagnostics_sha256=replay.digest(diagnostics),
        windows=windows,
        summary=stats.summarize(diagnostics),
        days=diagnostics,
    )


def run(periods=PERIODS, *, detail=False):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    for label in periods:
        with duckdb.connect(
            config={
                "threads": 4,
                "memory_limit": "5GB",
                "max_temp_directory_size": "0B",
            }
        ) as con:
            reports[label] = diagnose_period(con, store, ref.PERIODS[label])
    if replay.verified_files(store, ref.RELEASE) != files:
        raise ValueError("warm inputs changed")
    combined = stats.summarize([d for r in reports.values() for d in r["days"]])
    if not detail:
        for report in reports.values():
            del report["days"]
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        gross_only=True,
        survivorship_bias_resolved=False,
        release=ref.RELEASE,
        market_sha256=replay.digest(files),
        factor_version=VERSION,
        seed_contract_run=94,
        periods=reports,
        combined=combined,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--detail", action="store_true", help="Include each signal date")
    args = parser.parse_args()
    print(
        json.dumps(
            run([args.period] if args.period else PERIODS, detail=args.detail),
            default=str,
            allow_nan=False,
        )
    )
