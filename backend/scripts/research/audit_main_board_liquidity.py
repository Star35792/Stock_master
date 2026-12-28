"""Bound the effect of isolated daily liquidity-score changes on the frozen main-board band."""

import json
from bisect import bisect_left, bisect_right
from collections import Counter
from decimal import Decimal as D
from itertools import pairwise
from pathlib import Path

from scripts.research import (
    freeze_main_board as ranks,
    replay_dynamic_stock_pool as replay,
    replay_main_board as original,
)

SCALE = 10**10
LIMIT = 10**24-1
RADII = (125, 1000)
VERSION = "main-board-amount-bounds-v1"


def units(amount):
    """Use the exact positive grid of the DECIMAL(24,10) factor panel."""
    if not isinstance(amount, D) or not amount.is_finite():
        raise ValueError("off-grid amount")
    value = amount*SCALE
    if not 1 <= value <= LIMIT or value != int(value):
        raise ValueError("off-grid amount")
    return int(value)


def pair_contribution(x, y):
    return 2*(x > y) + (x == y)


def worst_pair(a, b, values, bounds, risk):
    """Minimize a's advantage over b. All other names can move independently."""
    if a == b:
        raise ValueError("distinct competitors required")
    x, y = bounds[a][0], bounds[b][1]
    adverse = {a: x, b: y}
    diff = risk[b]-risk[a] + pair_contribution(x, y) - pair_contribution(y, x)

    def contribution(z):
        return pair_contribution(x, z) - pair_contribution(y, z)

    for s, (low, high) in bounds.items():
        if s in (a, b):
            continue
        # Only the two equality points, the endpoints and a reachable interior
        # point can attain distinct minima. Prefer the original value on a tie.
        choices = (values[s], low, high, x, y, x+1, y+1)
        best = min((z for z in choices if low <= z <= high), key=contribution)
        adverse[s] = best
        diff += contribution(best)
    return diff, adverse


def witness(pairs, values, bounds, risk, band, *, membership):
    for count, (a, b) in enumerate(pairs, start=1):
        diff, moved = worst_pair(a, b, values, bounds, risk)
        if diff > 0 or (diff == 0 and a < b):
            continue
        liquidity = ranks.old.twice_ranks(moved)
        order = sorted(values, key=lambda s: (risk[s]-liquidity[s], s))
        replacement = order[:len(band)]
        if (
            not all(lo <= moved[s] <= hi for s, (lo, hi) in bounds.items())
            or diff != liquidity[a]-risk[a] - (liquidity[b]-risk[b])
            or order.index(a) < order.index(b)
            or (membership and set(replacement) == set(band))
        ):
            raise ValueError("no feasible rank reversal")
        changes = [(s, moved[s]-values[s]) for s in sorted(values) if values[s] != moved[s]]
        return dict(
            pair=(a, b), gap=diff, changed=len(changes), changes_sha256=replay.digest(changes),
            max_change_units=max(abs(delta) for _, delta in changes),
            entrants=sorted(set(replacement)-set(band)), checked=count,
        )
    return None


def certify(values, risk, band, radius):
    """Fast sufficient bounds, then exact pairwise minima only for overlapping bounds."""
    if (
        set(risk) != values.keys() or not set(band) <= values.keys()
        or len(band) != len(set(band)) or type(radius) is not int or radius < 0
        or any(type(n) is not int or not 1 <= n <= LIMIT for n in values.values())
    ):
        raise ValueError("invalid rank inputs")
    bounds = {s: (max(1, x-radius), min(LIMIT, x+radius)) for s, x in values.items()}
    ordered = sorted(values.values())
    # These sorted endpoint arrays are monotone transforms of sorted amounts.
    lows = [max(1, x-radius) for x in ordered]
    highs = [min(LIMIT, x+radius) for x in ordered]
    best, worst = {}, {}
    for s, (lo, hi) in bounds.items():
        # A boundary equality may give a half rank. Rounding outwards is conservative.
        best[s] = risk[s] - 2*(bisect_right(lows, hi)-1), s
        worst[s] = risk[s] - 2*bisect_left(highs, lo), s
    inside = set(band)
    cutoff = max((worst[s] for s in band), default=None)
    outsiders = sorted(
        (s for s in values if s not in inside and cutoff is not None and best[s] < cutoff),
        key=best.__getitem__,
    )
    boundary = [(a, b) for a in band for b in outsiders if worst[a] > best[b]]
    adjacent = [(a, b) for a, b in pairwise(band) if worst[a] > best[b]]
    return dict(
        membership=witness(boundary, values, bounds, risk, band, membership=True),
        order=witness(adjacent, values, bounds, risk, band, membership=False),
        boundary_pairs=len(boundary), adjacent_pairs=len(adjacent),
    )


def report(results):
    totals, examples = Counter(), []
    for day, row in results:
        totals["sessions"] += 1
        totals["boundary_pairs"] += row["boundary_pairs"]
        totals["adjacent_pairs"] += row["adjacent_pairs"]
        for category in ("membership", "order"):
            totals[category+"_stable" if row[category] is None else category+"_changed"] += 1
        if row["membership"] or row["order"]:
            if len(examples) < 8:
                examples.append((day, row))
        else:
            totals["ordered_band_stable"] += 1
    return dict(totals=totals, examples=examples, outcomes_sha256=replay.digest(results))


class Audit:
    def __init__(self):
        self.records = []
        self.results = {r: [] for r in RADII}

    def observe(self, day, eligible, risk, band):
        if self.records and self.records[-1][0] >= day:
            raise ValueError("duplicate or out-of-order section")
        values = {s: units(row[0]) for s, row in eligible.items()}
        if len(band) != min(ranks.BAND, len(values)):
            raise ValueError("incomplete rank band")
        self.records.append((
            day, len(values), min(values.values(), default=None),
            replay.digest([(s, v, risk[s]) for s, v in values.items()]),
        ))
        previous = None
        for radius in RADII:
            row = certify(values, risk, band, radius*SCALE)
            if previous and any(
                previous[k] and not row[k] for k in ("membership", "order")
            ):
                raise ValueError("wider range lost a feasible reversal")
            previous = row
            self.results[radius].append((day, row))


def run():
    baseline = ranks.risk.read_archive(
        (Path("data/backtests") / original.ARCHIVE).read_bytes(), original.SHA256,
    )
    audit = Audit()
    frozen = ranks.run(observe=audit.observe)
    days = [
        day for label in ranks.study.PERIODS for day, _ in frozen["periods"][label]["tape"]
    ]
    if (
        json.loads(json.dumps(frozen, default=str)) != baseline
        or len(days) != 2210 or days != [x[0] for x in audit.records]
        or not baseline["research_only"] or baseline["pit_verified"]
        or baseline["tradability_verified"] or baseline["survivorship_bias_resolved"]
    ):
        raise ValueError("changed baseline tape or source")
    return dict(
        research_only=True, pit_verified=False, ex_post=True, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, anchor_sha256=original.SHA256,
        sessions=len(days), rated=sum(x[1] for x in audit.records),
        minimum_units=min(x[2] for x in audit.records if x[1]), scale=SCALE,
        sections_sha256=replay.digest(audit.records),
        scenarios={k: report(rows) for k, rows in audit.results.items()},
        **{k: baseline[k] for k in (
            "market_sha256", "release", "status_sha256", "catalog_sha256", "calendar_sha256",
        )},
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
