"""Two pre-trade rankings in one equal-weight stock account. Research only."""

import argparse
import json
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from statistics import median

from app.backtest import TargetWeightSignal
from app.strategies import MultiFactorStrategy
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_fallbacks as fallback,
    compare_stock_gate_effects as gates,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.continuous_stock_replay import FEE_RATES, StockWindow
from scripts.research.diagnose_stock_factors import PERIODS
from scripts.research.dynamic_stock_universe import SelectionPath, daily_ics, rank_day
from scripts.research.stock_market_alignment import load_markets
from scripts.research.stock_training_labels import HOLD, LONG_TRAIN, fit

SIZE = 20
SPREAD = Decimal("0.05")
VENUES = fallback.SUFFIXES


@dataclass(frozen=True)
class Allocation:
    long_seats: int = 10
    second_fixed: bool = False
    reverse: bool = False
    require_liquidity: bool = False
    style_switch: bool = False


ACCOUNTS = {
    "long": Allocation(20),
    "short_fit": Allocation(0),
    "balanced_second": Allocation(second_fixed=True),
    "split": Allocation(),
    "long5": Allocation(5),
    "long15": Allocation(15),
    "reversed": Allocation(reverse=True),
    "liquid": Allocation(require_liquidity=True),
    "style": Allocation(style_switch=True),
}


def relative_style(con, day):
    """Fix two equal-sized groups at t-20 before observing their 20-session returns."""
    rows = con.execute(
        """
        SELECT start.trade_date, start.symbol, start.liquidity_20, finish.momentum_20
        FROM panel start JOIN sessions s ON s.seq=start.seq+20
        LEFT JOIN panel finish ON finish.symbol=start.symbol AND finish.seq=s.seq
        WHERE s.trade_date=? AND start.liquidity_20 IS NOT NULL
          AND (ends_with(start.symbol,'.SH') OR ends_with(start.symbol,'.SZ'))
        ORDER BY start.liquidity_20, start.symbol
        """, [day],
    ).fetchall()
    size = len(rows) // 5
    if not size or len({r[1] for r in rows}) != len(rows) or len({r[0] for r in rows}) != 1:
        raise ValueError("invalid style formation universe")

    def group(items):
        values = [x for _, _, _, x in items if x is not None]
        if not values:
            raise ValueError("no continuous style returns")
        return dict(
            members=size, observed=len(values), missing=size-len(values), median=median(values),
            members_sha256=replay.digest([r[:3] for r in items]),
            observations_sha256=replay.digest(items),
        )

    low, high = group(rows[:size]), group(rows[-size:])
    spread = high["median"] - low["median"]
    return dict(
        formed=rows[0][0], universe=len(rows), low=low, high=high, spread=spread,
        switch=spread > SPREAD,
    )


def combine(first, second, seats):
    """First ranking has priority. Fill skips only prior selections, never failed trades."""
    if not 0 <= seats <= SIZE:
        raise ValueError("invalid seat allocation")
    taken = set(first[:seats])
    if len(taken) != seats:
        raise ValueError("incomplete or duplicate primary picks")
    depth = 0
    if seats < SIZE:
        for symbol in second:
            depth += 1
            taken.add(symbol)
            if len(taken) == SIZE:
                break
    if len(taken) != SIZE:
        raise ValueError("insufficient distinct names for target")
    return taken, dict(second_depth=depth, skipped_overlap=depth - (SIZE - seats))


def append_basket(path, day, selected):
    """Equal 5% targets before lot sizes, cash reserve, caps and trading checks."""
    if len(selected) != SIZE or any(not s.endswith(VENUES) for s in selected):
        raise ValueError("invalid target basket")
    signals = [
        TargetWeightSignal(day, s, Decimal(0)) for s in sorted(path.previous - selected)
    ]
    signals.extend(TargetWeightSignal(day, s, Decimal(1) / SIZE) for s in sorted(selected))
    path.signals.extend(signals)
    path.previous = set(selected)


def fit_short(candidates, evidence, train, policy):
    # The evidence is shared by refits. Hash only mature values for this fit.
    dates = ref.mature_ic_days(train, policy)
    sliced = {
        s.factor_name: {
            d: evidence[s.factor_name][d] for d in dates if d in evidence[s.factor_name]
        }
        for s in candidates
    }
    if not any(sliced.values()):
        raise ValueError("no mature short-fit evidence")
    info = dict(
        train=[train[0], train[-1]], last_start=dates[-1], horizon=policy.ic_horizon,
        counts={k: len(v) for k, v in sliced.items()},
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in sliced.items()}),
    )
    try:
        selection = ref.select_window(candidates, sliced, train, policy)
    except ref.InsufficientTrainingFactors as exc:
        return [], dict(**info, gate="exit", reason=str(exc))
    return selection.selected_specs, dict(
        **info, gate="pass", selection_sha256=replay.digest(selection.summary()),
        selected=[asdict(s) for s in selection.selected_specs],
    )


def select_baskets(long, short, fixed, liquid, switch):
    """All inputs are venue-filtered lists in their original full-universe order."""
    chosen, details = {}, {}
    for name, trial in ACCOUNTS.items():
        a, b = long, fixed if trial.second_fixed else short
        n = trial.long_seats
        if trial.reverse:
            a, b, n = b, a, SIZE - n
        if trial.style_switch and switch:
            a = b = fixed
        if trial.require_liquidity:
            a, b = [s for s in a if s in liquid], [s for s in b if s in liquid]
        chosen[name], details[name] = combine(a, b, n)
    base = chosen["split"]
    for name, basket in chosen.items():
        details[name]["replacements_vs_split"] = len(base - basket)
    return chosen, details


def make_paths(con, days, config, candidates, daily):
    if config["top_n"] != SIZE or config["rebalance_interval"] != HOLD or config["signal_lag"] != 1:
        raise ValueError("unexpected dual ranking contract")
    policy = ref.build_training_selection_policy("training_ic_v2", ic_horizon=HOLD)
    last = LONG_TRAIN + (len(days) - LONG_TRAIN - 1) // ref.TEST * ref.TEST
    evidence = daily_ics(con, days[LONG_TRAIN-ref.TRAIN], days[last-1], horizon=HOLD)
    top = MultiFactorStrategy(top_n=SIZE, allowed_security_types={"stock"})
    paths = {name: SelectionPath() for name in ACCOUNTS}
    windows, details = [], []
    for i in range(LONG_TRAIN, len(days), ref.TEST):
        train, test = days[i-LONG_TRAIN:i], days[i:i+ref.TEST]
        dates = test[::HOLD]
        long, primary = fit(candidates, {"close1": daily}, train, risk.CANDIDATE)
        short, secondary = fit_short(candidates, evidence, days[i-ref.TRAIN:i], policy)
        # StockWindow describes the valuation calendar only. The two actual
        # factor sets, priorities and switch state are recorded independently.
        windows.append(StockWindow(config, test, dates, [], []))
        decisions = []
        details.append(dict(
            train=[train[0], train[-1]], test=[test[0], test[-1]],
            primary=primary, secondary=secondary, decisions=decisions,
        ))
        for d in dates:
            ranks = {}
            for specs in (long or ref.BALANCED, short or ref.BALANCED, ref.BALANCED):
                key = tuple(specs)
                if key not in ranks:
                    full = rank_day(con, specs, d, top)
                    ranks[key] = tuple(s for s in full.ranked if s.endswith(VENUES))
            style = relative_style(con, d)
            liquid, fingerprint = fallback.liquid_names(con, d, fallback.MIN_AMOUNT)
            baskets, checks = select_baskets(
                ranks[tuple(long or ref.BALANCED)], ranks[tuple(short or ref.BALANCED)],
                ranks[tuple(ref.BALANCED)], liquid, style["switch"],
            )
            for name, basket in baskets.items():
                append_basket(paths[name], d, basket)
            decisions.append(dict(day=d, style=style, amount_sha256=fingerprint, accounts=checks))
    return {n: (p, windows) for n, p in paths.items()}, details, policy


def compare(con, store, period):
    history, control, days, config, candidates, daily = risk.prepare_period(con, store, period)
    test = days[LONG_TRAIN:]
    paths, windows, policy = make_paths(con, days, config, candidates, daily)
    markets = load_markets(con, test)
    reports = gates.evaluate_paths(con, test, paths, markets)
    if control != replay.control_digest(con, history, period.end):
        raise ValueError("control changed during replay")
    if markets != load_markets(con, test):
        raise ValueError("benchmark changed during replay")
    for account in reports.values():
        for report in account.values():
            report["concentration"] = fallback.concentration(report)
    return dict(
        history=history, control_sha256=control, sessions_sha256=replay.digest(days),
        test_sha256=replay.digest(test), target_suffixes=VENUES,
        execution={k: config[k] for k in (
            "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *FEE_RATES,
        )},
        markets={k: v.summary() for k, v in markets.items()},
        primary=risk.CANDIDATE.contract(LONG_TRAIN), secondary=policy.to_snapshot(),
        fixed_specs=[asdict(s) for s in ref.BALANCED], min_amount=fallback.MIN_AMOUNT,
        trials={name: asdict(t) for name, t in ACCOUNTS.items()},
        style_switch_threshold=SPREAD,
        style_switch_dates=[
            d["day"] for w in windows for d in w["decisions"] if d["style"]["switch"]
        ],
        joint_fit_counts=dict(Counter(
            f"{w['primary']['gate']}/{w['secondary']['gate']}" for w in windows
        )),
        windows=windows,
        comparisons={
            f"{name}_vs_split": {
                k: gates.compare_reports(reports["split"][k], reports[name][k])
                for k in gates.SCENARIOS
            }
            for name in ACCOUNTS if name != "split"
        },
        accounts=reports,
    )


def run(periods=PERIODS, *, summary=False):
    return gates.replay_periods(
        periods, compare, "dual_stock_rankings_v1", summary, ("windows", "comparisons"),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--period", choices=PERIODS)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run([args.period] if args.period else PERIODS, summary=args.summary),
                     sort_keys=True, default=str))
