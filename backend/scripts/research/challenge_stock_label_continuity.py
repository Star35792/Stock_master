"""Separate missing sessions, training cohorts and next-open labels. Research only."""

import argparse
import json
from decimal import Decimal

import duckdb

from app.factors.rank_ic import mean
from app.services.training_factor_selector import InsufficientTrainingFactors
from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_factor_portfolios as portfolios,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import StockWindow, validate_windows
from scripts.research.dynamic_stock_universe import (
    KNOWN_FACTORS,
    SelectionPath,
    _rank_ics,
    _training_return,
    rank_day,
    select_window,
)

# All four arms hold for 20 sessions. The latter two need one extra observed session.
LAGS = dict(plain=20, continuous=20, matched_close=21, next_open=21)
CONTRASTS = {"continuous": "plain", "matched_close": "continuous", "next_open": "matched_close"}


def training_scope(con, train):
    """Use the same start rows throughout. Never apply this mask to a decision pool."""
    if len(train) < ref.TRAIN or train != sorted(set(train)):
        raise ValueError("invalid training calendar")
    con.execute("""
        CREATE TEMP TABLE training_scope AS
        SELECT a.symbol, a.trade_date, a.seq, n.seq IS NOT NULL AS endpoint,
               coalesce(n.segment=a.segment, false) AS contiguous,
               coalesce(z.segment=a.segment, false) AS matched,
               b.adjusted_open AS entry_open, z.adjusted_open AS exit_open
        FROM label_bars a
        LEFT JOIN label_bars n ON n.symbol=a.symbol AND n.seq=a.seq+20 AND n.trade_date<=?
        LEFT JOIN label_bars z ON z.symbol=a.symbol AND z.seq=a.seq+21 AND z.trade_date<=?
        LEFT JOIN label_bars b ON b.symbol=a.symbol AND b.seq=a.seq+1
        WHERE a.trade_date BETWEEN ? AND ?
    """, [train[-1], train[-1], train[0], train[-21]])
    rows = con.execute("""
        SELECT trade_date, count(*), count(*) FILTER (WHERE endpoint),
               count(*) FILTER (WHERE contiguous), count(*) FILTER (WHERE matched),
               count(*) FILTER (WHERE matched AND (
                   NOT contiguous OR coalesce(entry_open,0)<=0 OR coalesce(exit_open,0)<=0
               ))
        FROM training_scope GROUP BY trade_date ORDER BY trade_date
    """).fetchall()
    if (
        [row[0] for row in rows] != train[:-20] or rows[-1][4]
        or any(bad or not 0 <= m <= c <= e <= n for _, n, e, c, m, bad in rows)
    ):
        raise ValueError("inconsistent label coverage or segment assignment")
    starts, endpoints, same_segment, common = (sum(r[i] for r in rows) for i in range(1, 5))
    return dict(
        signal_days=len(rows), starts=starts, missing_endpoint=starts - endpoints,
        endpoints=endpoints, internal_break=endpoints - same_segment,
        continuous=same_segment, final_start_excluded=rows[-1][3],
        lost_next_session=same_segment - rows[-1][3] - common, matched=common,
        daily_sha256=replay.digest(rows),
    )


def alternative_ics(con, arm, coverage):
    if arm not in CONTRASTS:
        raise ValueError("unknown label comparison")
    mask = "contiguous" if arm == "continuous" else "matched"
    prices = ("s.exit_open", "s.entry_open") if arm == "next_open" else ("n.close", "p.close")
    con.create_function("training_return", _training_return)
    try:
        con.execute(f"""
            CREATE TEMP TABLE pairs AS
            SELECT p.trade_date, {", ".join(f"p.{k}" for k in KNOWN_FACTORS)},
                training_return({prices[0]}::VARCHAR, {prices[1]}::VARCHAR)
                    ::DECIMAL(38,30) AS forward_return
            FROM training_scope s
            JOIN panel p USING (symbol,trade_date,seq)
            JOIN panel n ON n.symbol=s.symbol AND n.seq=s.seq+20
            WHERE s.{mask}
        """)
    finally:
        con.remove_function("training_return")
    try:
        count, observed = con.execute(
            "SELECT count(*), count(forward_return) FROM temp.pairs",
        ).fetchone()
        expected = coverage["continuous" if arm == "continuous" else "matched"]
        if not count or count != expected or observed != count:
            raise ValueError("incomplete target cohort")
        return _rank_ics(con)
    finally:
        con.execute("DROP TABLE temp.pairs")


def sliced_ics(arm, evidence, train):
    """A later refit can see a label ending today. A previous refit cannot."""
    if len(train) != ref.TRAIN or train != sorted(set(train)):
        raise ValueError("invalid training window")
    days = train[:-LAGS[arm]]
    sliced = {k: {d: values[d] for d in days if d in values} for k, values in evidence.items()}
    if not any(sliced.values()):
        raise ValueError("no mature label evidence")
    return sliced


def build_paths(con, days, config, candidates, policy, evidence):
    if (
        (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (20, 20, 1)
        or policy.ic_horizon != 20 or set(evidence) != LAGS.keys()
    ):
        raise ValueError("unexpected timing or label contract")
    paths = {name: SelectionPath() for name in LAGS}
    decisions = []
    windows = []
    strategy = MultiFactorStrategy(top_n=20, allowed_security_types={"stock"})
    for i in range(ref.TRAIN, len(days), ref.TEST):
        train, test = days[i-ref.TRAIN:i], days[i:i+ref.TEST]
        dates = test[::20]
        fits = {}
        cache = {}
        for arm, path in paths.items():
            data = sliced_ics(arm, evidence[arm], train)
            info = fits[arm] = dict(
                last_label_start=train[-LAGS[arm]-1],
                evidence_sha256=replay.digest({k: list(v.items()) for k, v in data.items()}),
                observations={s.factor_name: len(data[s.factor_name]) for s in candidates},
            )
            if not any(info["observations"].values()):
                raise ValueError("no candidate ICs")
            try:
                selected = select_window(candidates, data, train, policy)
            except InsufficientTrainingFactors as exc:
                specs, scale = ref.BALANCED, study.SCALE
                info.update(gate="fallback_reduced30", reason=str(exc))
            else:
                specs, scale = selected.selected_specs, Decimal(1)
                info.update(gate="pass", selection_sha256=replay.digest(selected.summary()))
            info["factors"] = {s.factor_name: s.higher_is_better for s in specs}
            for day in dates:
                key = day, tuple(specs)
                if key not in cache:
                    cache[key] = rank_day(con, specs, day, strategy)
                ref.append_targets(strategy, path, cache[key], scale=scale)
        decisions.append(dict(train=[train[0], train[-1]], test=[test[0], test[-1]], fits=fits))
        windows.append(StockWindow(config, test, dates, [], []))
    validate_windows(windows, days[ref.TRAIN:])
    return paths, windows, decisions


def compare_ics(left, right):
    result = {}
    for name, original in left.items():
        other = right[name]
        dates = sorted(original.keys() & other.keys())
        result[name] = dict(
            paired_days=len(dates), base_only=len(original)-len(dates),
            candidate_only=len(other)-len(dates),
            mean_delta=mean([other[d] - original[d] for d in dates]),
            mean_absolute_delta=mean([abs(other[d] - original[d]) for d in dates]),
        )
    return result


def prepare(con, store, period):
    control, config, candidates, days, policy, original, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", include_label_bars=True,
    )
    last_fit = range(ref.TRAIN, len(days), ref.TEST)[-1]
    coverage = training_scope(con, days[:last_fit])
    try:
        evidence = dict(plain=original)
        for arm in CONTRASTS:
            evidence[arm] = alternative_ics(con, arm, coverage)
    finally:
        con.execute("DROP TABLE temp.training_scope")
    paths, windows, decisions = build_paths(con, days, config, candidates, policy, evidence)
    inputs = dict(
        control_sha256=control, sessions_sha256=replay.digest(days), policy=policy.to_snapshot(),
        coverage=coverage, windows=decisions, test=[period.start, period.end], days=period.sessions,
        ic_changes={k: compare_ics(evidence[v], evidence[k]) for k, v in CONTRASTS.items()},
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *ref.FEE_RATES,
        )},
    )
    return inputs, paths, windows


def experiment(con, store, period):
    inputs, paths, windows = prepare(con, store, period)
    accounts = {
        name: portfolios.evaluate(
            con, path, windows, scenarios=study.SCENARIOS, include_equity=True,
        ) for name, path in paths.items()
    }
    comparisons = {
        arm: {
            scenario: study.comparison(
                accounts[base][scenario], accounts[arm][scenario],
                Decimal(inputs["execution"]["initial_cash"]),
            ) for scenario in study.SCENARIOS
        } for arm, base in CONTRASTS.items()
    }
    for row in accounts.values():
        row["adjacent"].pop("daily_equity", None)
    if inputs["control_sha256"] != replay.control_digest(con, period.history, period.end):
        raise ValueError("control inputs changed")
    return dict(
        **inputs, targets_sha256={k: replay.digest(v.signals) for k, v in paths.items()},
        accounts=accounts, comparisons=comparisons,
    )


def run(periods=study.PERIODS, *, evaluate=experiment):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = evaluate(con, store, ref.PERIODS[label])
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, seed_contract_run=94, release=ref.RELEASE,
        market_sha256=replay.digest(files), band_rule_version=ref.BAND_RULE_VERSION,
        status_policy=ref.STATUS_POLICY, factor_version=ref.VERSION,
        last_observation_lag=LAGS, comparisons=CONTRASTS,
        block_sessions=study.BLOCK, draws=study.DRAWS, seed=study.SEED, periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run([args.period] if args.period else study.PERIODS)
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
