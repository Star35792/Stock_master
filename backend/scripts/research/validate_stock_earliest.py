"""Independent 600-session historical stress check for five fixed stock accounts.

The legacy v1 strategy encountered a suspension on an ex-date in this period.
Any unsettled action blocks its own complete scenario. No window is dropped.
"""

import argparse
import json
from dataclasses import asdict

from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_dual_rankings as dual,
    compare_stock_fallbacks as fallback,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    validate_stock_continuity as study,
)
from scripts.research.continuous_stock_replay import FEE_RATES, validate_windows
from scripts.research.dynamic_stock_universe import HISTORY, KNOWN_FACTORS
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN

ACCOUNTS = ("baseline", "long", "split", "style", "style75")


def warmup(con, days):
    """Check the full calendar, separately measuring limited factor prehistory."""
    if not days or days != sorted(set(days)) or len(days) <= LONG_TRAIN:
        raise ValueError("invalid historical session grid")
    matrix = con.execute("""
        SELECT trade_date, count(*) FROM panel
        WHERE trade_date <= ? GROUP BY trade_date ORDER BY trade_date
    """, [days[-1]]).fetchall()
    earlier = [d for d, _ in matrix if d < days[0]]
    if [d for d, _ in matrix if d >= days[0]] != days:
        raise ValueError("missing historical cross-section")
    factors = list(KNOWN_FACTORS)
    query = ", ".join(f"min(trade_date) FILTER (WHERE {k} IS NOT NULL)" for k in factors)
    first = con.execute(
        f"SELECT {query} FROM panel WHERE trade_date BETWEEN ? AND ?",
        [days[0], days[LONG_TRAIN-1]],
    ).fetchone()
    if not all(first):
        raise ValueError("factor unavailable throughout first training block")
    return dict(
        start=days[0], train_end=days[LONG_TRAIN-1],
        first_observed=matrix[0][0], earlier_sections=len(earlier),
        calendar_sha256=replay.digest(matrix),
        minimum_rows=min(n for d, n in matrix if d >= days[0]),
        first_valid=dict(zip(factors, first, strict=True)),
        partial_prehistory=any(d > days[0] for d in first),
        observations_required={k: HISTORY[k] for k in factors},
    )


def training_counts(days, fits):
    summaries = []
    for i, window in zip(range(LONG_TRAIN, len(days), ref.TEST), fits, strict=True):
        if (
            window["train"] != [days[i-LONG_TRAIN], days[i-1]]
            or window["secondary"]["train"] != [days[i-ref.TRAIN], days[i-1]]
            or window["test"] != [days[i], days[min(i+ref.TEST, len(days))-1]]
        ):
            raise ValueError("training schedule changed")
        a, b = window["primary"], window["secondary"]
        for counts, bound in (
            (a["observations"], LONG_TRAIN - 1), (b["counts"], ref.TRAIN - HOLD),
        ):
            if set(counts) != set(KNOWN_FACTORS) or any(
                not 0 < v <= bound for v in counts.values()
            ):
                raise ValueError("missing or immature factor evidence")
        summaries.append(dict(
            start=days[i], end=window["test"][1], primary=a["observations"], secondary=b["counts"],
            primary_gate=a["gate"], secondary_gate=b["gate"],
            switched=[d["day"] for d in window["decisions"] if d["style"]["switch"]],
        ))
    return summaries


def compare(con, store, period):
    if period != ref.PERIODS["earliest"]:
        raise ValueError("expected the original 600-session stress period")
    history, control, days, config, candidates, daily = risk.prepare_period(con, store, period)
    test = days[LONG_TRAIN:]
    before = warmup(con, days)
    paths, fits, policy = dual.make_paths(con, days, config, candidates, daily)
    counts = training_counts(days, fits)
    windows = paths["split"][1]
    validate_windows(windows, test)
    local = study.segment_targets(con, paths, fits, sensitivity=True)
    frozen = {k: (study.continuous_path(local[k], windows), windows) for k in ACCOUNTS}
    markets = load_markets(con, test)
    reports = gates.evaluate_paths(con, test, frozen, markets)
    for account in reports.values():
        for report in account.values():
            report["concentration"] = fallback.concentration(report)
    if control != replay.control_digest(con, history, period.end):
        raise ValueError("control changed during historical check")
    if markets != load_markets(con, test):
        raise ValueError("benchmark changed during historical check")
    return dict(
        history=history, control_sha256=control, sessions_sha256=replay.digest(days),
        start=test[0], end=test[-1], sessions=len(test), test_sha256=replay.digest(test),
        contracts={k: study.account_contract(k) for k in ACCOUNTS},
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED],
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        warmup=before, training=counts, decisions_sha256=replay.digest(fits), windows=fits,
        accounts=reports, history_previously_inspected=True,
    )


def run(*, summary=False):
    return gates.replay_periods(
        ("earliest",), compare, "stock_earliest_stress_v1", summary, ("windows",),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    print(json.dumps(run(summary=parser.parse_args().summary), sort_keys=True, default=str))
