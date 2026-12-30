"""Read-only recent-period execution sensitivity on matched daily status conflicts."""

import json
from pathlib import Path

import duckdb

from app.repositories.market.status_lineage import audit_conflicts
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.dynamic_stock_universe import VERSION
from scripts.research.stock_status_audit import STATUS_POLICY
from scripts.research.stock_training_labels import LONG_TRAIN

OUTCOMES = (
    "total",
    "drawdown",
    "two_sided_turnover",
    "average_exposure",
    "trades",
    "equity_sha256",
    "trades_sha256",
    "execution_events_sha256",
)


def summarize(row):
    result = {
        k: row[k]
        for k in (
            *OUTCOMES,
            "suspended_days_sha256",
            "blocked",
            "fees",
            "dividend_tax",
            "conflict_activity",
            "status_audit",
        )
        if k in row
    }
    if "attribution" in row:
        result["ledger_sha256"] = row["attribution"]["ledger_sha256"]
    return result


def compare_account(con, selection, checked):
    path, windows, decisions = selection
    signals_hash = replay.digest(path.signals)
    before, after = (
        portfolios.evaluate(con, path, windows, attribution_windows={}, checked_conflicts=allowed)
        for allowed in ({}, checked)
    )
    if replay.digest(path.signals) != signals_hash:
        raise ValueError("signals changed during the status comparison")
    pairs = {}
    for cost in portfolios.COSTS:
        baseline, trial = summarize(before[cost]), summarize(after[cost])
        for key in ("suspended_days_sha256", "fees", "dividend_tax"):
            if baseline.get(key) != trial.get(key):
                raise ValueError(f"unpaired account inputs: {key}")
        for key in ("observations_sha256", "adjacent_sha256"):
            if baseline.get("status_audit", {}).get(key) != trial.get("status_audit", {}).get(key):
                raise ValueError(f"unpaired status observations: {key}")
        delta = portfolios.paired(
            dict(reports=before, windows=decisions), dict(reports=after, windows=decisions), cost
        )
        if "blocked" not in delta:
            delta["identical"] = {k: baseline[k] == trial[k] for k in (*OUTCOMES, "ledger_sha256")}
        pairs[cost] = dict(baseline=baseline, trial=trial, comparison=delta)
    return dict(signals_sha256=signals_hash, windows_sha256=replay.digest(decisions), costs=pairs)


def _raw_layers(store, receipts):
    """Trace by original release path, never by the location of a shared Parquet file."""
    root = store.warm_root / "exported"
    layers = {}
    for path in receipts:
        parts = Path(path).relative_to(root).parts
        if len(parts) < 4 or parts[1:3] != ("raw", "daily_bar") or ".." in parts:
            raise ValueError(f"unexpected raw daily receipt path: {path}")
        layers[path] = parts[0]
    return layers


def run():
    period = ref.PERIODS["recent"]
    store = replay.WarmLayerStore()
    market = replay.verified_files(store, ref.RELEASE)
    receipts = replay.verified_files(store, ref.RELEASE, schema="raw")
    layers = _raw_layers(store, receipts)
    with duckdb.connect(
        config={"threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B"}
    ) as con:
        con.execute("SET TimeZone='UTC'")
        history, control, days, config, candidates, evidence = risk.prepare_period(
            con, store, period
        )
        paths, scope = risk.scope_paths(con, days, config, candidates, evidence)
        test = days[LONG_TRAIN:]
        checked, audit = audit_conflicts(con, test[0], test[-1], layers)
        accounts = {
            name: compare_account(con, selection, checked) for name, selection in paths.items()
        }
        if replay.control_digest(con, history, period.end) != control:
            raise ValueError("control inputs changed during the status comparison")
    if (
        replay.verified_files(store, ref.RELEASE) != market
        or replay.verified_files(store, ref.RELEASE, schema="raw") != receipts
    ):
        raise ValueError("warm inputs changed during the status comparison")
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        release=ref.RELEASE,
        seed_contract_run=94,
        factor_version=VERSION,
        baseline_policy=STATUS_POLICY,
        trial_policy="checked_treatment_v1",
        market_sha256=replay.digest(market),
        raw_sha256=replay.digest(receipts),
        raw_partitions=len(receipts),
        control_sha256=control,
        test_sha256=replay.digest(test),
        start=test[0],
        end=test[-1],
        sessions=len(test),
        initial_cash=replay.CAPITAL,
        fee_model=config["fee_model_version"],
        constraints=config["portfolio_constraints"],
        lot_size=config["lot_size"],
        ranking=risk.CANDIDATE.contract(LONG_TRAIN),
        target_scope=scope,
        lineage=audit,
        accounts=accounts,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, ensure_ascii=False, indent=2))
