"""Predeclared two-by-two test of downside risk and survivor lot drift on one continuous grid."""

import argparse
import json
from datetime import date
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from statistics import median

from app.backtest.engine import BacktestResult
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    challenge_small_stock_market_budget as market,
    challenge_small_stock_turnover as turn,
    compare_stock_rejection_factors as study,
    freeze_small_stock_downside as pick,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

ARCHIVE = "4e464388a53494b378fe87f6962a15f9bfcdc43f33c0c39c8aad71dab7d674f4"
ARMS = ("A", "B", "C", "D")
PAIRS = ("AD", "AB", "AC", "CD", "BD")
PRIMARY = "AD"
REQUIRED = ("base", "stress")


def restore(payload, original, reference):
    expected = dict(
        version=pick.VERSION, plan=pick.PLAN, factor_version=pick.ref.VERSION,
        calendar_sha256=reference["calendar_sha256"], market_sha256=original["market_sha256"],
        release=pick.ref.RELEASE, status_sha256=carry.STATUS, decisions_sha256=carry.DECISIONS,
        seats=8, band=16, interval=20, risks=list(pick.RISKS), liquidity=pick.LIQUIDITY,
        research_only=True, sessions=2210,
    )
    if any(payload.get(k) != v for k, v in expected.items()):
        raise ValueError("unverified stock selections")
    left, right = pick.RISKS
    baskets = {left: {}, right: {}}
    days = []
    for label in study.PERIODS:
        block = payload["periods"][label]
        if (
            block["control_sha256"] != original["periods"][label]["control_sha256"]
            or replay.digest(block["selections"]) != block["targets_sha256"]
        ):
            raise ValueError("changed selection inputs")
        for day, pair in block["selections"]:
            d = date.fromisoformat(day)
            if set(pair) != set(pick.RISKS) or (days and d <= days[-1]):
                raise ValueError("invalid risk calendar or keys")
            days.append(d)
            for name, tickers in pair.items():
                if len(tickers) != pick.SEATS or tickers != sorted(set(tickers)):
                    raise ValueError("invalid target list")
                baskets[name][d] = tuple(tickers)
    if replay.digest(days) != payload["calendar_sha256"]:
        raise ValueError("calendar mismatch")
    return dict(A=baskets[left], B=baskets[left], C=baskets[right], D=baskets[right])


class Observed(locked.Book):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owned = []
        self.targets = []

    def mark(self, d, inputs):
        super().mark(d, inputs)
        held = tuple(sorted(s for s, q in self.positions.items() if q))
        self.owned.append(self.owned[-1] if self.owned and held == self.owned[-1] else held)

    def allocate(self, d, inputs, weights, guard):
        if (
            guard or len(weights) != pick.SEATS
            or set(weights.values()) != {turn.HALF/pick.SEATS}
            or not all(turn.normal(inputs, s, d) for s in weights)
        ):
            raise ValueError("invalid equal-weight portfolio")
        self.targets.append((d, tuple(sorted(weights))))
        super().allocate(d, inputs, weights, guard)


class Unchanged(turn.Drift, Observed):
    """Drift alters only order quantities. The observed selection is still the original basket."""


class Account(carry.Account):
    def __init__(self, mode, *, name, records):
        super().__init__(mode)
        self.name = name
        self.records = records
        kind = Unchanged if name in ("B", "D") else Observed
        self.book = kind(self.book.costs, None)

    def summary(self, days, grid, ends):
        row = super().summary(days, grid, ends)
        if "total" in row:
            key = grid[0], self.mode, self.name
            b = self.book
            if (
                key in self.records or len(b.owned) != len(days)
                or [p.trade_date for p in b.daily] != days
                or [d for d, _ in b.targets] != grid
            ):
                raise ValueError("incomplete exposure record")
            self.records[key] = b
            row["same_trades_before_friction"] = row["total"] + row["costs"]["friction"]/small.CASH
            row["held_sha256"] = replay.digest(b.owned)
            row["targets_sha256"] = replay.digest(b.targets)
        return row


def local_results(book, row):
    start, first = small.CASH, 0
    blocks = []
    for boundary in row["boundaries"]:
        last = first
        while last < len(book.daily) and book.daily[last].trade_date <= boundary["day"]:
            last += 1
        days = book.daily[first:last]
        end = boundary["equity"]
        if (
            not days or days[-1].trade_date != boundary["day"]
            or days[-1].total_equity != end
        ):
            raise ValueError("mismatched segment valuation")
        blocks.append(dict(
            total=end/start-1, drawdown=small.drawdown_path(days, start)["drawdown"],
            profit=end-start,
        ))
        first, start = last, end
    if (
        first != len(book.daily) or len(blocks) != len(study.PERIODS)
        or start != row["final"] or sum(x["profit"] for x in blocks) != start-small.CASH
    ):
        raise ValueError("lost segment balance")
    return blocks


def shared(left, right):
    """Aggregate stock-days in the intersection and union. Two empty books add neither."""
    common = union = empty = 0
    for a, b in zip(left, right, strict=True):
        common += len(set(a) & set(b))
        union += len(set(a) | set(b))
        empty += not a and not b
    return dict(common=common, union=union, both_cash=empty)


def diagnostics(phase, mode, records, baskets, grid):
    active = phase["accounts"][mode]
    local, paths, results = {}, {}, {}
    for name in ARMS:
        row = active[name]
        if "total" not in row:
            continue
        b = records.pop((grid[0], mode, name))
        if b.targets != [(d, baskets[name][d]) for d in grid]:
            raise ValueError("order-dependent target mutation")
        paths[name] = b
        local[name] = local_results(b, row)
        results[name] = BacktestResult(small.CASH, row["final"], row["total"], [], [], b.daily)
    pairs = {}
    for key in PAIRS:
        a, b = key
        if a not in paths or b not in paths:
            pairs[key] = None
            continue
        contributions = [
            (y["profit"]-x["profit"])/small.CASH
            for x, y in zip(local[a], local[b], strict=True)
        ]
        if abs(sum(contributions)-(active[b]["total"]-active[a]["total"])) > D("1e-20"):
            raise ValueError("non-additive profit contributions")
        pairs[key] = dict(
            **risk.compare_daily(results[a], results[b]),
            segment_contributions=contributions,
            holdings=shared(paths[a].owned, paths[b].owned),
        )
    return dict(segments=local, pairs=pairs)


def primary(phases):
    matched = [
        p for p in phases if all(
            p["tests"][m]["pairs"][PRIMARY] is not None for m in REQUIRED
        )
    ]
    out = dict(offsets=[p["offset"] for p in matched], criteria_met=False)
    if not matched:
        return out
    for mode in REQUIRED:
        diffs, losses, parts = [], [], []
        for p in matched:
            rows = p["accounts"][mode]
            a, d = rows["A"], rows["D"]
            diffs.append(d["total"]-a["total"])
            losses.append(d["drawdown"]-a["drawdown"])
            parts.append(p["tests"][mode]["pairs"][PRIMARY]["segment_contributions"])
        sums = [sum(v) for v in zip(*parts, strict=True)]
        if len(sums) != len(study.PERIODS) or abs(sum(sums)-sum(diffs)) > D("1e-20"):
            raise ValueError("invalid main comparison")
        # Divide last. Repeating fractions must not turn an exact zero into a gain.
        rest = (sum(sums)-max(sums))/len(matched)
        groups = [x/len(matched) for x in sums]
        out[mode] = dict(
            median_net=median(diffs), median_drawdown_improvement=median(losses),
            both=sum(t > 0 and m > 0 for t, m in zip(diffs, losses, strict=True)),
            mean_contributions=dict(zip(study.PERIODS, groups, strict=True)),
            excluding_top=rest, supported=min(median(diffs), median(losses), rest) > 0,
        )
    out["criteria_met"] = all(out[m]["supported"] for m in REQUIRED)
    return out


def attribution(phases):
    """Use only one common set for all simple effects and interactions. Never divide returns."""
    matched = [
        p for p in phases if all(
            "total" in p["accounts"][m][n] for m in REQUIRED for n in ARMS
        )
    ]
    out = dict(offsets=[p["offset"] for p in matched])
    for mode in REQUIRED:
        group = out[mode] = {}
        for field in ("total", "same_trades_before_friction", "drawdown"):
            rows = []
            for phase in matched:
                a, b, c, d = (phase["accounts"][mode][k][field] for k in ARMS)
                rows.append(dict(AD=d-a, AB=b-a, AC=c-a, CD=d-c, BD=d-b, interaction=d-c-b+a))
            group[field] = {
                k: median(x[k] for x in rows) for k in (*PAIRS, "interaction")
            } if rows else None
    return out


def run(decisions, study_bytes, reference, selections):
    source = risk.read_archive(decisions, carry.DECISIONS)
    frozen = risk.read_archive(reference, market.ARCHIVE)
    payload = risk.read_archive(selections, ARCHIVE)
    baskets = restore(payload, source, frozen)
    days = list(baskets["A"])
    budgets = dict.fromkeys(days, turn.HALF)
    records = {}
    report = carry.run(
        decisions, study_bytes, names=(carry.BASE, *ARMS), extra=dict.fromkeys(ARMS, budgets),
        variants={n: partial(Account, name=n, records=records) for n in ARMS}, baskets=baskets,
    )
    market.verify_control(report, frozen)
    prices, totals = market.controls(after_replay=True)
    if list(prices) != days or list(totals) != days:
        raise ValueError("benchmark and portfolio calendar differ")
    levels = [totals[days[0]], *(totals[d] for d in report["months"])]
    for phase in report["phases"]:
        grid = days[phase["offset"]::carry.HOLD]
        phase["tests"], phase["monthly"] = {}, {}
        phase["shared_targets"] = sum(len(
            set(baskets["A"][d]) & set(baskets["C"][d])
        ) for d in grid)
        for mode, rows in phase["accounts"].items():
            phase["tests"][mode] = diagnostics(phase, mode, records, baskets, grid)
            rows.pop(carry.BASE)
            phase["monthly"][mode] = {n: market.monthly(v, levels) for n, v in rows.items()}
    if records:
        raise ValueError("unused complete paths")
    report.update(
        segmented_selection=False, segmented_reference=True,
        attribution=attribution(report["phases"]),
        plan=pick.PLAN, primary=primary(report["phases"]), groups=ARMS, budget=turn.HALF,
        reference_sha256=market.ARCHIVE, baskets_sha256=ARCHIVE,
        total_sha256=market.index.LEVEL_HASH, sources_sha256=market.index.HISTORY_HASH,
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--selections", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(
            args.decisions.read_bytes(), args.study.read_bytes(),
            args.reference.read_bytes(), args.selections.read_bytes(),
        ), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
