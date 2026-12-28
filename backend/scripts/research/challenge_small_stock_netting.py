"""Match closing notional after lot rounding. Test only skipping small top-ups separately."""

from collections import defaultdict
from decimal import Decimal as D
from statistics import mean

from scripts.research import (
    challenge_small_stock_budget as budgets,
    challenge_small_stock_drawdown as risk,
    compare_small_stock_batches as batches,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    small_stock_close_orders as locked,
)

BATCHES = "4f333477dac2b69258d204290c7043abc0c4e15a00c791753214869b1cff7115"
GRID = tuple(D(i)/40 for i in range(41))
PAIRS = (
    ("projected", "blend"), ("nearest", "blend"), ("blend", "topups"),
    ("latest", "topups"), ("latest", "blend"),
)


class MatchedBook(locked.Book):
    """Search closing order sizes for exposure, never using P&L or a future fill."""

    def allocate(self, d, inputs, weights, guard):
        if guard or len(weights) != 8 or len(set(weights.values())) != 1:
            raise ValueError("expected eight equal projection weights")
        target = sum(weights.values(), D())
        if not 0 <= target <= 1:
            raise ValueError("invalid target exposure")
        best = None
        for budget in sorted({*GRID, target} if target else {D()}):
            # Superseded orders never survive a fresh decision. Trial books own no history.
            trial = locked.Book(
                self.costs, self.policy, self.floor, cash=self.cash, peak=self.peak,
                positions=defaultdict(int, self.positions), prices=self.prices.copy(),
                daily=[self.daily[-1]],
            )
            trial.allocate(d, inputs, dict.fromkeys(weights, budget/8), False)
            projected = trial.projected_exposure(d, inputs)
            criterion = (abs(projected-target), abs(budget-target), budget, projected)
            if best is None or criterion < best:
                best = criterion
        super().allocate(d, inputs, dict.fromkeys(weights, best[2]/8), False)
        if self.projected_exposure(d, inputs) != best[3]:
            raise ValueError("trial projection is not reproducible")


class TopUpBook(locked.Book):
    """Keep new positions and all sells, ignore only small increments to an existing lot."""

    def freeze(self, d, inputs, requests, *, second=False):
        keep = {}
        for s, target in requests.items():
            held = self.positions.get(s, 0)
            bar = inputs.quotes.get((s, d))
            extra = (target-held)//batches.small.LOT*batches.small.LOT
            if (
                held > 0 and extra > 0 and bar and not bar.is_suspended
                and (s, d) not in inputs.suspended_days and (s, d) not in inputs.marks
                and self.policy.status.get((s, d)) == "normal"
                and 0 < bar.close*extra < budgets.FLOOR
            ):
                self.counts["small_topup"] += 1
            else:
                keep[s] = target
        super().freeze(d, inputs, keep, second=second)


def paired(left, right):
    result = risk.compare_daily(left, right)
    if result is not None:
        changes = [
            b.market_value/b.total_equity - a.market_value/a.total_equity
            for a, b in zip(left.equity_curve, right.equity_curve, strict=True)
        ]
        result.update(
            exposure_delta=mean(changes), mean_abs_exposure_gap=mean(map(abs, changes)),
            maximum_abs_exposure_gap=max(map(abs, changes)),
        )
    return result


def projection_gap(anchor, candidate):
    if not anchor or anchor.keys() != candidate.keys():
        raise ValueError("different planning dates")
    return mean(abs(w-candidate[d]) for d, w in anchor.items())


def evaluate(con, sessions, paths, offset):
    if not 0 <= offset < batches.STEP:
        raise ValueError("unexpected phase")
    signals = paths[offset]+paths[offset+batches.STEP]
    names = batches.baskets(signals, sessions[offset::batches.STEP])
    market = batches.small.inputs_for(con, signals, sessions)
    latest, blend, checks = batches.weights(names, market[0])
    accounts, comparisons = {}, {}
    for mode in risk.SCENARIOS:
        rows = accounts[mode] = {}
        curves = {}
        plans = {}
        for key, selection, book in (
            ("blend", blend, locked.Book), ("latest", latest, locked.Book),
            ("topups", blend, TopUpBook),
        ):
            rows[key], curves[key], plans[key] = batches.simulate(
                con, sessions, market, selection, mode, book_type=book,
            )
        for key, book in (("projected", locked.Book), ("nearest", MatchedBook)):
            if curves["blend"] is None:
                rows[key], curves[key] = dict(blocked="unavailable projection source"), None
                continue
            selection = batches.projected(names, plans["blend"])
            rows[key], curves[key], plans[key] = batches.simulate(
                con, sessions, market, selection, mode, book_type=book,
            )
            if curves[key] is not None:
                rows[key]["mean_abs_plan_gap"] = projection_gap(plans["blend"], plans[key])
        comparisons[mode] = {
            f"{x}_to_{y}": paired(curves[x], curves[y]) for x, y in PAIRS
        }
    # Only new accounts and diagnostics survive. Replays of the other three are hash-checked.
    original = {
        s: {k: row[k] for k in ("latest", "blend", "projected")}
        for s, row in accounts.items()
    }
    projected_gap = {
        s: r["projected"].pop("mean_abs_plan_gap", None) for s, r in original.items()
    }
    return dict(
        offset=offset, first=min(names), checks_sha256=replay.digest(checks),
        reference_sha256=replay.digest(original), projected_gap=projected_gap,
        accounts={s: {k: row[k] for k in ("nearest", "topups")} for s, row in accounts.items()},
        comparisons=comparisons,
    )


def compare_matched(con, store, label, frozen, anchor):
    period = ref.PERIODS[label]
    decisions = {}

    def remember(grid, selections):
        # One compact copy of each closing decision for the subsequent continuous replay.
        _, plans, _ = risk.schedules(selections, grid)
        for d in grid:
            if d in decisions:
                raise ValueError("overlapping calendars")
            decisions[d] = {
                n: compact_weights(plans[n][d]) for n in ("original20", "retain8")
            }

    control, sessions, paths, digest = batches.prepare(
        con, store, label, frozen, anchor, on_phase=remember,
    )
    if sorted(decisions) != sessions:
        raise ValueError("incomplete decision archive")
    rows = [evaluate(con, sessions, paths, offset) for offset in range(batches.STEP)]
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control changed")
    return dict(
        start=period.start, end=period.end, sessions=len(sessions), control_sha256=control,
        baskets_sha256=digest, phases=rows, decisions=sorted(decisions.items()),
    )


def compact_weights(weights):
    if not weights:
        return [], None
    if len(set(weights.values())) != 1 or min(weights.values()) <= 0:
        raise ValueError("expected equal weights")
    return sorted(weights), next(iter(weights.values()))


def verify(result, previous):
    for field in ("phase_sha256", "order_sha256", "market_sha256", "initial_cash", "budget"):
        if str(result[field]) != str(previous[field]):
            raise ValueError("mismatched starting account or market")
    for label, period in result["periods"].items():
        original = previous["periods"][label]
        for field in ("baskets_sha256", "control_sha256", "sessions"):
            if period[field] != original[field]:
                raise ValueError("changed reference inputs")
        for x, y in zip(period["phases"], original["phases"], strict=True):
            if (
                x["offset"] != y["offset"] or x["checks_sha256"] != y["checks_sha256"]
                or x["reference_sha256"] != replay.digest(y["accounts"])
            ):
                raise ValueError("changed reference projection or fills")


def run(phase_bytes, order_bytes, batch_bytes, periods=study.PERIODS):
    previous = risk.read_archive(batch_bytes, BATCHES)
    result = batches.run(phase_bytes, order_bytes, periods, experiment=compare_matched)
    verify(result, previous)
    result.update(
        baseline_sha256=BATCHES, budget_grid=GRID, increment=budgets.FLOOR,
    )
    return result


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=Path, required=True)
    parser.add_argument("--orders", type=Path, required=True)
    parser.add_argument("--batches", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        args.phases.read_bytes(), args.orders.read_bytes(),
        args.batches.read_bytes(),
        [args.period] if args.period else study.PERIODS,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
