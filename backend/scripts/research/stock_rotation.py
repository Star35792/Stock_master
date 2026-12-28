"""Matched portfolio clocks. Rankings are always indexed by (available refit, close)."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    validate_stock_continuity as study,
    validate_stock_schedule as schedule,
)
from scripts.research.continuous_stock_replay import StockWindow
from scripts.research.stock_training_labels import HOLD

N = schedule.N
HALF = schedule.HALF
TRIALS = ("sync", "resize", "deferred", "fresh", "independent")
PAIRS = (
    ("sync", "resize"), ("resize", "deferred"), ("resize", "fresh"),
    ("fresh", "independent"), ("sync", "deferred"), ("sync", "fresh"),
    ("sync", "independent"),
)
SUFFIX = "_reject30"
ACCOUNTS = (*TRIALS, *(n+SUFFIX for n in TRIALS))
EDGES = (*PAIRS, *((a+SUFFIX, b+SUFFIX) for a, b in PAIRS))


@dataclass(frozen=True)
class Clock:
    session: int
    observation: int
    refit: int


def clock(variant, start, size):
    if variant not in TRIALS or not 0 <= start < HOLD or start >= size:
        raise ValueError("invalid clock")
    interval = HOLD if variant == "sync" else HALF
    result = []
    for i in range(start, size, interval):
        within = (i-start) % HOLD
        observed = i-within if variant in {"resize", "deferred"} else i
        first = start + (within if variant == "independent" else 0)
        epoch = first + (observed-first) // ref.TEST * ref.TEST
        result.append(Clock(i, observed, epoch))
    return result


def required_rankings(starts, size):
    return {
        (c.refit, c.observation)
        for p in starts for variant in TRIALS for c in clock(variant, p, size)
    }


def with_common_budget(path, days, rankings, start):
    """Keep the same primary v2 budget until its next 60-session refit.

    Independent half-portfolio refits affect selection only. Their own pass
    flags must not create a different budget at an intermediate rebalance.
    """
    budgets = {}
    for i in range(start, len(days), HALF):
        epoch = start+(i-start)//ref.TEST*ref.TEST
        passed = rankings[epoch, epoch].gate
        budgets[days[i]] = {"budget": Decimal(1) if passed else Decimal("0.3")}
    return risk.scaled_path(path, budgets)


def ordered_twenty(row):
    left, right = (row.fixed, row.fixed) if row.switch else (row.long, row.short)
    a = list(left[:N//2])
    b = [s for s in right if s not in a][:N//2]
    target, keep = schedule.choose(row, "style")
    if (
        len(a) != len(b) or set(a+b) != set(target) or set(a[::2]+b[::2]) != keep
    ):
        raise ValueError("ordered ranking differs from equal-weight selection")
    return a, b


def half_delayed(previous, current):
    """Preserve the old odd ranks and fill exclusively from the new full basket."""
    keep = {s for group in previous for s in group[1::2]}
    remaining = [
        [s for s in group[::2]+group[1::2] if s not in keep] for group in current
    ]
    chosen = [s for side in remaining for s in side[:N//4]]
    shortfall = N//2 - len(chosen)
    spare = [s for side in remaining for s in side[N//4:]]
    picked = set(chosen + spare[:shortfall])
    if len(keep) != N//2 or len(picked) != N//2 or picked & keep:
        raise ValueError("could not keep exactly half of the previous basket")
    return keep | picked, keep, shortfall


def path(days, config, rankings, variant, start):
    if (
        not days or days != sorted(set(days)) or config["top_n"] != N
        or config["signal_lag"] != 1 or config["rebalance_interval"] != HOLD
    ):
        raise ValueError("invalid rotation calendar or execution contract")
    times = clock(variant, start, len(days))
    baskets, retained, kept, prior = {}, {}, set(), None
    shortfalls = Counter()
    for c in times:
        d, row = days[c.session], rankings[c.refit, c.observation]
        if variant in {"fresh", "independent"}:
            if kept:
                retained[d] = kept
            basket, kept = schedule.choose(row, "style", kept)
        else:
            ordered = ordered_twenty(row)
            if variant == "deferred" and prior is not None and c.observation == c.session:
                names, retained[d], shift = half_delayed(prior, ordered)
                basket = dict.fromkeys(names, Decimal("0.05"))
                shortfalls[shift] += 1
            else:
                basket = dict.fromkeys(ordered[0]+ordered[1], Decimal("0.05"))
            if c.observation == c.session:
                prior = ordered
            elif ordered != prior:
                raise ValueError("a frozen half used a different ranking")
        baskets[d] = basket
    stride = HOLD if variant == "sync" else HALF
    calendar = {**config, "rebalance_interval": stride}
    windows = []
    for i in range(0, len(days), ref.TEST):
        span = days[i:i+ref.TEST]
        windows.append(StockWindow(calendar, span, [d for d in span if d in baskets], [], []))
    result = study.continuous_path(baskets, windows)
    previous = set()
    turnover = []
    for target in baskets.values():
        turnover.append(len(set(target)-previous))
        previous = set(target)
    return result, windows, dict(
        interval=stride, first_signal=days[start], last_signal=days[times[-1].session],
        new_targets_after_entry=sum(turnover[1:]), max_new_after_entry=max(turnover[1:], default=0),
        last_signal_has_next_session=times[-1].session+1 < len(days),
        final_half_outside=variant == "deferred" and len(times) > 1 and len(times) % 2 == 1,
        selections=len(baskets), scheduled_keeps=sum(map(len, retained.values())),
        kept_sha256=replay.digest([(d, sorted(v)) for d, v in retained.items()]),
        reallocated_slots=dict(shortfalls),
        decisions_sha256=replay.digest([(v.refit, v.observation, v.session) for v in times]),
        style_signal_closes=sum(
            c.session == c.observation and rankings[c.refit, c.observation].switch for c in times
        ),
    )
