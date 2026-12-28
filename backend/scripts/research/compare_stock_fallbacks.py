"""Research-only policy comparisons for the grouped 260-session stock selector.

Every account has an independent target history. The same rejected training
window is either exited or assigned a fixed portfolio at a stated budget.
No benchmark or execution-day observation is used for ranking or sizing.
"""

import argparse
import json
from dataclasses import asdict, dataclass
from decimal import Decimal

from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import SelectionPath, _RankBufferStrategy, rank_day
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import LONG_TRAIN, fit

SUFFIXES = risk.SCOPE["sh_sz"]
MIN_AMOUNT = Decimal("20000000")


@dataclass(frozen=True)
class Trial:
    fallback: Decimal = Decimal(1)
    budget: Decimal = Decimal(1)
    require_liquidity: bool = False
    buffer: bool = False


TRIALS = {
    "exit": Trial(fallback=Decimal(0)),
    "reduced30": Trial(fallback=Decimal("0.30")),
    "fixed": Trial(),
    "fixed75": Trial(budget=Decimal("0.75")),
    "liquid": Trial(require_liquidity=True),
    "keep40": Trial(buffer=True),
}


def liquid_names(con, day, floor):
    """Past 20 complete sessions' mean amount in CNY, including the signal close."""
    rows = con.execute(
        "SELECT symbol, liquidity_20 FROM panel "
        "WHERE trade_date=? AND liquidity_20>=? ORDER BY symbol", [day, floor],
    ).fetchall()
    return {s for s, _ in rows if s.endswith(SUFFIXES)}, replay.digest(rows)


def make_paths(con, days, config, candidates, evidence):
    top_n = config["top_n"]
    interval = config["rebalance_interval"]
    if top_n != risk.CANDIDATE.top_n or interval != 20 or config["signal_lag"] != 1:
        raise ValueError("unexpected stock execution contract")
    top = MultiFactorStrategy(top_n=top_n, allowed_security_types={"stock"})
    buffered = _RankBufferStrategy(top_n=top_n, allowed_security_types={"stock"})
    paths = {name: (SelectionPath(rank_buffer=t.buffer), []) for name, t in TRIALS.items()}
    decisions = []
    for i in range(LONG_TRAIN, len(days), ref.TEST):
        train = days[i - LONG_TRAIN:i]
        test = days[i:i + ref.TEST]
        dates = test[::interval]
        specs, info = fit(candidates, {"close1": evidence}, train, risk.CANDIDATE)
        if (info["gate"] == "pass") != bool(specs) or info["gate"] not in ("pass", "exit"):
            raise ValueError("inconsistent fit decision")
        detail = []
        decisions.append(dict(
            train=[train[0], train[-1]], test=[test[0], test[-1]], fit=info, dates=detail,
        ))
        for name, trial in TRIALS.items():
            path, windows = paths[name]
            active = specs or (list(ref.BALANCED) if trial.fallback else [])
            windows.append(StockWindow(config, test, dates, active, []))
            if not active:
                ref.exit_targets(path, test[0])
        for day in dates:
            ranking = rank_day(con, specs or ref.BALANCED, day, top)
            eligible = {s for s in ranking.ranked if s.endswith(SUFFIXES)}
            snapshot = dict(day=day, candidates=len(eligible))
            liquid = set()
            if specs:
                liquid, key = liquid_names(con, day, MIN_AMOUNT)
                snapshot.update(liquid_candidates=len(eligible & liquid), amount_sha256=key)
            for name, trial in TRIALS.items():
                path, _ = paths[name]
                if not specs and not trial.fallback:
                    continue
                pool = liquid if specs and trial.require_liquidity else eligible
                scale = trial.budget * (Decimal(1) if specs else trial.fallback)
                ref.append_targets(buffered if trial.buffer else top, path, ranking, pool, scale)
            selected = paths["fixed"][0].previous
            snapshot.update(
                replaced_by_liquidity=len(selected - paths["liquid"][0].previous),
                replaced_by_buffer=len(selected - paths["keep40"][0].previous),
            )
            detail.append(snapshot)
    return paths, decisions


def concentration(report):
    """Decompose realized wealth, never imply an account skipped the best window."""
    if "blocked" in report:
        return dict(blocked=report["blocked"])
    periods = report["periods"]
    best = max(periods, key=lambda p: p["net_return"])
    others = (1 + report["total"]) / (1 + best["net_return"]) - 1
    return dict(
        best_start=best["start"], best_end=best["end"], best_return=best["net_return"],
        other_windows_compounded=others,
        positive_windows=sum(p["net_return"] > 0 for p in periods),
    )


def compare(con, store, period):
    history, control, days, config, candidates, daily = risk.prepare_period(con, store, period)
    test = days[LONG_TRAIN:]
    paths, windows = make_paths(con, days, config, candidates, daily)
    markets = load_markets(con, test)
    reports = gates.evaluate_paths(con, test, paths, markets)
    if control != replay.control_digest(con, history, period.end):
        raise ValueError("control changed during replay")
    if markets != load_markets(con, test):
        raise ValueError("benchmark changed during replay")
    for account in reports.values():
        for report in account.values():
            report["concentration"] = concentration(report)
    specs = [asdict(s) for s in ref.BALANCED]
    return dict(
        history=history, control_sha256=control, sessions_sha256=replay.digest(days),
        test_sha256=replay.digest(test), target_suffixes=SUFFIXES, min_amount=MIN_AMOUNT,
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        selection=risk.CANDIDATE.contract(LONG_TRAIN), fixed_specs=specs,
        trials={name: asdict(t) for name, t in TRIALS.items()},
        rejected_starts=[w["test"][0] for w in windows if w["fit"]["gate"] == "exit"],
        windows=windows,
        comparisons={
            f"{name}_vs_{base}": {
                k: gates.compare_reports(reports[base][k], reports[name][k])
                for k in gates.SCENARIOS
            }
            for name, base in (
                ("reduced30", "exit"), ("fixed", "exit"), ("fixed", "reduced30"),
                ("fixed75", "fixed"), ("liquid", "fixed"), ("keep40", "fixed"),
            )
        },
        accounts=reports,
    )


def run(periods=PERIODS, *, summary=False):
    return gates.replay_periods(
        periods, compare, "grouped_stock_fallbacks_v1", summary, ("windows", "comparisons"),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run([args.period] if args.period else PERIODS, summary=args.summary),
                     sort_keys=True, default=str))
