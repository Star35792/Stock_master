"""Post-fit risk controls for the 260-session grouped volatility research candidate."""

import argparse
import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import duckdb

from scripts.research import (
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath, build_history, daily_ics
from scripts.research.stock_status_audit import STATUS_POLICY
from scripts.research.stock_training_labels import LONG_TRAIN, SUITES

CANDIDATE = SUITES["stability"]["long_group"]
SCOPE = {"sh_sz": (".SH", ".SZ")}
RANKINGS = {
    "candidate": CANDIDATE,
    "keep40": replace(CANDIDATE, buffer=True),
    "top30": replace(CANDIDATE, top_n=30),
}
BUDGETS = {
    "breadth": ("candidate", None),
    "keep40_breadth": ("keep40", None),
    "fixed50": ("candidate", Decimal("0.50")),
    "fixed75": ("candidate", Decimal("0.75")),
}


def signal_breadth(con, dates):
    """Positive fraction of same-day stocks with continuous 60-session momentum."""
    rows = con.execute(
        """
        SELECT trade_date,count(*) FILTER (WHERE momentum_60>0),count(momentum_60)
        FROM panel WHERE trade_date IN (SELECT unnest(?)) GROUP BY trade_date ORDER BY trade_date
    """,
        [dates],
    ).fetchall()
    if [d for d, _, _ in rows] != dates:
        raise ValueError("missing breadth date")
    return {
        d: dict(positive=n, observed=total, budget=ref.breadth_weight(n, total))
        for d, n, total in rows
    }


def scaled_path(path, observations, fixed=None):
    """Scale accepted positive targets only. Do not reselect, shift, or delete exits."""
    return SelectionPath(
        rank_buffer=path.rank_buffer,
        signals=[
            replace(
                s,
                target_weight=s.target_weight
                * (fixed if fixed is not None else observations[s.signal_date]["budget"]),
            )
            if s.target_weight > 0
            else s
            for s in path.signals
        ],
    )


def risk_paths(con, days, config, candidates, evidence):
    raw = portfolios.make_paths(
        con,
        days,
        LONG_TRAIN,
        config,
        candidates,
        {"close1": evidence},
        RANKINGS,
    )
    dates = sorted({s.signal_date for s in raw["candidate"][0].signals if s.target_weight > 0})
    observations = signal_breadth(con, dates) if dates else {}
    for name, (source, fixed) in BUDGETS.items():
        path, windows, decisions = raw[source]
        raw[name] = (scaled_path(path, observations, fixed), windows, decisions)
    return raw, observations


def scope_paths(con, days, config, candidates, evidence):
    """Single fixed venue comparison, without consulting any status observations."""
    paths = portfolios.make_paths(
        con,
        days,
        LONG_TRAIN,
        config,
        candidates,
        {"close1": evidence},
        {"candidate": CANDIDATE, "sh_sz": CANDIDATE},
        target_suffixes=SCOPE,
    )
    original, _, original_fit = paths["candidate"]
    trial, _, trial_fit = paths["sh_sz"]
    if original_fit != trial_fit:
        raise ValueError("training changed during the target scope check")
    before, after = (
        {(s.signal_date, s.symbol) for s in path.signals if s.target_weight > 0}
        for path in (original, trial)
    )
    counts = Counter(d for d, _ in before)
    if (
        any(n != CANDIDATE.top_n for n in counts.values())
        or counts != Counter(d for d, _ in after)
        or any(s.endswith(SCOPE["sh_sz"]) for _, s in before - after)
        or any(not s.endswith(SCOPE["sh_sz"]) for _, s in after)
    ):
        raise ValueError("target market filter changed eligible picks or rebalance dates")
    return paths, dict(
        target_suffixes=SCOPE["sh_sz"],
        original_targets=len(before),
        replaced_targets=len(before - after),
        affected_dates=len({d for d, _ in before - after}),
        removed_by_suffix=dict(Counter(s.rsplit(".", 1)[-1] for _, s in before - after)),
    )


def paired_summary(accounts):
    edges = [("candidate", k) for k in accounts if k != "candidate"]
    edges.extend(
        [
            ("keep40", "keep40_breadth"),
            ("breadth", "keep40_breadth"),
            ("fixed75", "breadth"),
            ("fixed50", "breadth"),
        ]
    )
    return {
        f"{trial}_vs_{base}": {
            k: portfolios.paired(accounts[base], accounts[trial], k) for k in portfolios.COSTS
        }
        for base, trial in edges
        if base in accounts and trial in accounts
    }


def prepare_period(con, store, period, *, attached=False):
    history = period.history - timedelta(days=270)
    if attached:
        replay.set_market_dates(con, history, period.end)
    else:
        replay.prepare_market(con, store, ref.RELEASE, history, period.end)
    control = replay.control_digest(con, history, period.end)
    anchor = replay.reference_days(con)
    config, candidates, _ = replay.baseline(con, 94, anchor[-180:-60], anchor[-60:])
    ref.period_days(con, period)
    sessions = [r[0] for r in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()]
    if len(sessions) < LONG_TRAIN + period.sessions + 60:
        raise ValueError("insufficient prehistory")
    days = sessions[-LONG_TRAIN - period.sessions :]
    build_history(con, break_ambiguous_actions=True, include_label_bars=True)
    last = LONG_TRAIN + (period.sessions - 1) // ref.TEST * ref.TEST
    evidence = daily_ics(con, days[0], days[last - 1])
    return history, control, days, config, candidates, evidence


def compare(con, store, period, *, scope_check=False):
    history, control, days, config, candidates, evidence = prepare_period(con, store, period)
    if scope_check:
        paths, selection = scope_paths(con, days, config, candidates, evidence)
        observations = {}
    else:
        paths, observations = risk_paths(con, days, config, candidates, evidence)
        selection = None
    accounts = {}
    spans = {}
    for name in ["candidate", *(k for k in paths if k != "candidate")]:
        path, windows, decisions = paths[name]
        source, fixed = BUDGETS.get(name, (name, Decimal(1)))
        reports = portfolios.evaluate(con, path, windows, attribution_windows=spans)
        contract = dict(
            ranking=(CANDIDATE if scope_check else RANKINGS[source]).contract(LONG_TRAIN),
            target_suffixes=SCOPE.get(name),
            fixed_target=fixed,
            dynamic_rule="half_below_50pct_positive_60" if fixed is None else None,
        )
        if name == "candidate":
            for k, r in reports.items():
                own = r.get("attribution", {}).get("own")
                if own:
                    spans[k] = (own["start"], own["end"])
        accounts[name] = dict(
            windows=decisions,
            accepted=sum(w["gate"] == "pass" for w in decisions),
            contract=contract,
            signals_sha256=replay.digest(path.signals),
            reports=reports,
        )
    if replay.control_digest(con, history, period.end) != control:
        raise ValueError("control inputs changed during risk analysis")
    return dict(
        control_sha256=control,
        initial_cash=replay.CAPITAL,
        constraints=config["portfolio_constraints"],
        fee_model=config["fee_model_version"],
        lot_size=config["lot_size"],
        sessions_sha256=replay.digest(days),
        test_sha256=replay.digest(days[LONG_TRAIN:]),
        breadth=[dict(day=d, **row) for d, row in observations.items()],
        reduced=None if scope_check else sum(row["budget"] < 1 for row in observations.values()),
        target_scope=selection,
        comparisons=paired_summary(accounts),
        accounts=accounts,
    )


def compact(period):
    """Keep peak dates, the largest loss and like-for-like returns in CLI summaries."""
    accounts = portfolios.compact(period)
    for name, account in period["accounts"].items():
        for cost, report in account["reports"].items():
            row = accounts[name][cost]
            if "unknown_status" in report:
                row["unknown_status"] = {
                    k: v for k, v in report["unknown_status"].items() if k != "details"
                }
            if "blocked" in report:
                continue
            analysis = report["attribution"]
            own = analysis["own"]
            common = own if name == "candidate" else analysis["reference"]
            row["candidate_interval_return"] = common["net_return"] if common else None
            row["risk_window"] = None
            if own:
                symbols = own["symbols"]
                row["risk_window"] = {
                    **{k: own[k] for k in ("start", "end", "sessions", "net_pnl", "recovered_on")},
                    "stock_count": symbols["count"],
                    "negative_stocks": symbols["negative"],
                    "worst_stock": next(iter(symbols["worst"]), None),
                }
    return dict(
        reduced=period["reduced"], target_scope=period.get("target_scope"), accounts=accounts
    )


def run(periods=PERIODS, *, summary=False, scope_check=False):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    results = {}
    for label in periods:
        with duckdb.connect(
            config={
                "threads": 4,
                "memory_limit": "5GB",
                "max_temp_directory_size": "0B",
            }
        ) as con:
            row = compare(con, store, ref.PERIODS[label], scope_check=scope_check)
            results[label] = compact(row) if summary else row
    if replay.verified_files(store, ref.RELEASE) != files:
        raise ValueError("warm inputs changed during risk analysis")
    return dict(
        research_only=True,
        pit_verified=False,
        tradability_verified=False,
        survivorship_bias_resolved=False,
        seed_contract_run=94,
        market_sha256=replay.digest(files),
        release=ref.RELEASE,
        status_policy=STATUS_POLICY,
        band_rule_version=ref.BAND_RULE_VERSION,
        factor_version=VERSION,
        periods=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--scope-check", action="store_true", help="Compare SH/SZ targets only")
    args = parser.parse_args()
    print(
        json.dumps(
            run(
                [args.period] if args.period else PERIODS,
                summary=args.summary,
                scope_check=args.scope_check,
            ),
            default=str,
            allow_nan=False,
        )
    )
