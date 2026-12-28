"""Isolate rejected-window factor weights on identical daily universes. Research only."""

import argparse
import json
from dataclasses import replace
from decimal import Decimal
from random import Random

import duckdb

from app.factors.rank_ic import mean, rank_information_coefficient
from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_factor_portfolios as portfolios,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.dynamic_stock_universe import SelectionPath, rank_day

PERIODS = ("earliest", "early", "original", "bridge", "recent")
SCENARIOS = ("adjacent", "stored", "double", "stress")
DROPS = {f"omit_{s.factor_name}": s.factor_name for s in ref.BALANCED}
SCALE = Decimal("0.3")
BLOCK, DRAWS, SEED = 60, 2000, 20261228


def rejection_rankings(con, day, strategy):
    """Keep zero-weight columns in coverage, ranking sample and tie handling."""
    full = rank_day(con, ref.BALANCED, day, strategy)
    rankings = {"plain": full}
    for name, drop in DROPS.items():
        specs = [
            replace(s, weight=Decimal(0)) if s.factor_name == drop else s for s in ref.BALANCED
        ]
        ranking = rank_day(con, specs, day, strategy)
        if ranking.scores.keys() != full.scores.keys():
            raise ValueError("factor ablation changed the eligible pool")
        rankings[name] = ranking
    return rankings


def rejected(info):
    if info["gate"] not in ("pass", "fallback_reduced30"):
        raise ValueError("unexpected training outcome")
    return info["gate"] == "fallback_reduced30"


def factor_paths(con, windows, decisions):
    strategy = MultiFactorStrategy(
        top_n=windows[0].config["top_n"], allowed_security_types={"stock"},
    )
    paths = {name: SelectionPath() for name in ("plain", *DROPS)}
    scores = {}
    for window, info in zip(windows, decisions, strict=True):
        fallback = rejected(info)
        if fallback and window.specs != ref.BALANCED:
            raise ValueError("rejection must bind the fixed comparator")
        for day in window.dates:
            if fallback:
                rankings = rejection_rankings(con, day, strategy)
                scores[day] = {k: r.scores for k, r in rankings.items()}
            else:
                full = rank_day(con, window.specs, day, strategy)
                rankings = dict.fromkeys(paths, full)
            for name, path in paths.items():
                ref.append_targets(
                    strategy, path, rankings[name], scale=SCALE if fallback else Decimal(1),
                )
    return paths, scores


def score_diagnostics(con, scores, sessions):
    """Post-selection RankIC. A missing session breaks the label, never the stock pool."""
    rows = []
    for day, variants in scores.items():
        i = sessions.index(day)
        pool = variants["plain"].keys()
        row = dict(day=day, eligible=len(pool), end=None, observed=0, ic={})
        rows.append(row)
        if i + 20 >= len(sessions):
            continue
        end = sessions[i + 20]
        labels = con.execute("""
            SELECT p.symbol, p.close, n.close
            FROM panel p JOIN panel n ON n.symbol=p.symbol AND n.seq=p.seq+20
            JOIN label_bars a ON a.symbol=p.symbol AND a.seq=p.seq
            JOIN label_bars b ON b.symbol=n.symbol AND b.seq=n.seq AND b.segment=a.segment
            WHERE p.trade_date=? AND n.trade_date=? AND a.trade_date=? AND b.trade_date=?
            ORDER BY p.symbol
        """, [day, end, day, end]).fetchall()
        returns = {s: last / first - 1 for s, first, last in labels if s in pool}
        if len({s for s, _, _ in labels}) != len(labels):
            raise ValueError("duplicate forward labels")
        row.update(
            end=end, observed=len(returns),
            ic={name: rank_information_coefficient(values, returns)
                for name, values in variants.items()},
        )
    common = [r["ic"] for r in rows if r["ic"] and None not in r["ic"].values()]
    return dict(
        days=rows, comparable=len(common),
        mean_ic={k: mean([r[k] for r in common]) for k in ("plain", *DROPS)},
    )


def paired_blocks(left, right, initial):
    """Paired circular moving blocks, one reset period at a time. No iid assumption."""
    if len(left) != len(right) or len(left) < BLOCK or min(initial, *left, *right) <= 0:
        raise ValueError("invalid paired equity curves")
    # Telescoping relative log returns. Start with the same capital, including day one.
    relative = [(b / a).ln() for a, b in zip(left, right, strict=True)]
    changes = [x - y for x, y in zip(relative, [Decimal(), *relative[:-1]], strict=True)]
    n = len(changes)
    prefix = [Decimal()]
    for x in changes + changes[:BLOCK]:
        prefix.append(prefix[-1] + x)
    rng = Random(SEED)
    samples = []
    for _ in range(DRAWS):
        total = Decimal()
        for offset in range(0, n, BLOCK):
            j = rng.randrange(n)
            total += prefix[j + min(BLOCK, n - offset)] - prefix[j]
        samples.append(total)
    samples.sort()
    return dict(
        relative_wealth=right[-1] / left[-1] - 1,
        low=samples[DRAWS // 40 - 1].exp() - 1, high=samples[39 * DRAWS // 40 - 1].exp() - 1,
        without_best_three=(relative[-1] - sum(sorted(changes)[-3:])).exp() - 1,
    )


def comparison(a, b, initial):
    if "blocked" in a or "blocked" in b:
        return dict(blocked=[a.get("blocked"), b.get("blocked")])
    pairs = list(zip(a["periods"], b["periods"], strict=True))
    if not pairs or any(
        (x["start"], x["end"]) != (y["start"], y["end"]) for x, y in pairs
    ):
        raise ValueError("unpaired test dates")
    result = {
        f"{k}_delta": b[k] - a[k] for k in (
            "total", "drawdown", "two_sided_turnover", "average_exposure", "explicit_fees",
        )
    }
    result.update(
        wins=sum(y["net_return"] > x["net_return"] for x, y in pairs),
        losses=sum(y["net_return"] < x["net_return"] for x, y in pairs),
    )
    if "daily_equity" in a or "daily_equity" in b:
        result["blocks"] = paired_blocks(a["daily_equity"], b["daily_equity"], initial)
    return result


def experiment(con, store, period, build=factor_paths, *, controls=None, scenarios=SCENARIOS):
    control, config, candidates, days, policy, evidence, ambiguous = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", include_label_bars=True,
    )
    if (config["top_n"], config["rebalance_interval"], config["signal_lag"]) != (20, 20, 1):
        raise ValueError("unexpected anchor parameters")
    windows, decisions, oracle = ref.make_paths(
        con, days, config, candidates, evidence, policy, "reduced30",
    )
    paths, scores = build(con, windows, decisions)
    if replay.digest(paths["plain"].signals) != replay.digest(oracle["plain"].signals):
        raise ValueError("original targets or exits changed")
    if controls is None:
        controls = {name: "plain" for name in paths if name != "plain"}
    elif (
        set(controls) | set(controls.values()) != paths.keys()
        or set(controls) & set(controls.values())
    ):
        raise ValueError("each path must be a candidate or its matched control")
    sessions = days[ref.TRAIN:]
    accounts = {
        name: portfolios.evaluate(con, path, windows, scenarios=scenarios, include_equity=True)
        for name, path in paths.items()
    }
    comparisons = {
        name: {
            scenario: comparison(
                accounts[control_name][scenario], accounts[name][scenario],
                Decimal(config["initial_cash"]),
            ) for scenario in scenarios
        }
        for name, control_name in controls.items()
    }
    for results in accounts.values():
        results["adjacent"].pop("daily_equity", None)
    diagnostic = score_diagnostics(con, scores, sessions) if scores else None
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control inputs changed during replay")
    return dict(
        start=sessions[0], end=sessions[-1], days=len(sessions), control_sha256=control,
        sessions_sha256=replay.digest(days), policy=policy.to_snapshot(),
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        ambiguous_actions=ambiguous,
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *ref.FEE_RATES,
        )},
        windows=[{k: v for k, v in w.items() if k != "decisions"} for w in decisions],
        targets_sha256={k: replay.digest(v.signals) for k, v in paths.items()},
        accounts=accounts, comparisons=comparisons, score_diagnostics=diagnostic,
    )


def run(periods=PERIODS, *, build=factor_paths, controls=None, scenarios=SCENARIOS):
    if "adjacent" not in scenarios:
        raise ValueError("adjacent reference is required")
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = experiment(
                con, store, ref.PERIODS[label], build, controls=controls, scenarios=scenarios,
            )
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed during replay")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, seed_contract_run=94, release=ref.RELEASE,
        market_sha256=replay.digest(files), band_rule_version=ref.BAND_RULE_VERSION,
        status_policy=ref.STATUS_POLICY, factor_version=ref.VERSION,
        experiment=build.__name__, block_sessions=BLOCK, draws=DRAWS, seed=SEED, periods=reports,
        **({"pair_controls": controls} if controls is not None else {}),
    )


def main(build=factor_paths, *, controls=None, scenarios=SCENARIOS):
    parser = argparse.ArgumentParser(description=build.__doc__ or __doc__)
    parser.add_argument("--period", choices=PERIODS)
    arg = parser.parse_args()
    report = run(
        [arg.period] if arg.period else PERIODS, build=build,
        controls=controls, scenarios=scenarios,
    )
    print(json.dumps(
        report, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))


if __name__ == "__main__":
    main()
