"""Matched account summaries for one frozen window. No scoring, selection or promotion."""

import re
from collections import Counter
from decimal import Decimal as D, DecimalException, Inexact, localcontext
from itertools import product
from statistics import median
from typing import NamedTuple

VERSION = "mixed_account_pairs_v1"
PLAN = "b646b48"
OFFSETS = tuple(range(0, 60, 3))
INTERVALS = (20, 60)
FLAGS = (False, True)
REQUIRED = 11
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class _Success(NamedTuple):
    total: D
    drawdown: D
    sharpe: D | None


def _number(value):
    if isinstance(value, str) and NUMBER.fullmatch(value):
        value = D(value)
    if not isinstance(value, D) or not value.is_finite():
        raise ValueError("expected finite Decimal or JSON number string")
    return value


def _outcome(row):
    if "blocked" in row:
        reason = row["blocked"]
        if (
            not isinstance(reason, str) or not reason.strip()
            or any(row.get(k) is not None for k in _Success._fields)
        ):
            raise ValueError("ambiguous blocked account")
        return reason
    if not all(k in row for k in _Success._fields):
        raise ValueError("missing complete-account metric")
    total, drawdown = _number(row["total"]), _number(row["drawdown"])
    if total <= -1 or not -1 < drawdown <= 0 or drawdown > total:
        raise ValueError("invalid cumulative return or signed drawdown")
    sharpe = None if row["sharpe"] is None else _number(row["sharpe"])
    if sharpe is None and (total or drawdown):
        raise ValueError("undefined Sharpe requires flat equity")
    return _Success(total, drawdown, sharpe)


def _grid(rows, names):
    if not isinstance(names, (list, tuple, set, frozenset)) or not all(
        isinstance(k, str) and k and k.strip() == k for k in names
    ) or "old" not in names or len(set(names)) != len(names):
        raise ValueError("unique account names including old required")
    order = ("old", *sorted(set(names)-{"old"}))
    groups = dict((key, {}) for key in product(order, INTERVALS, FLAGS, FLAGS))
    if not isinstance(rows, list) or len(rows) != len(groups)*len(OFFSETS):
        raise ValueError("incomplete account grid")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("expected an account record")
        name, interval = row.get("name"), row.get("interval")
        supplemental, stress = row.get("supplemental"), row.get("stress")
        offset = row.get("offset")
        if not (
            isinstance(name, str) and name in order
            and type(interval) is int and interval in INTERVALS
            and type(supplemental) is bool and type(stress) is bool
            and type(offset) is int and offset in OFFSETS
        ):
            raise ValueError("invalid account identity or starting offset")
        group = groups[name, interval, supplemental, stress]
        if offset in group:
            raise ValueError("duplicate account identity and offset")
        group[offset] = _outcome(row)
    # Exact cardinality + unique valid keys implies the entire product is present.
    return groups


def _median(values):
    return median(values) if values else None


def _group(accounts, key, blocks):
    valid = {i: accounts[i] for i in OFFSETS if isinstance(accounts[i], _Success)}
    reasons = Counter(x for x in accounts.values() if isinstance(x, str))
    for reason, count in sorted(reasons.items()):
        blocks.append(dict(**key, reason=reason, count=count))
    summary = dict(**key, complete=len(valid), blocked=reasons.total())
    for k in _Success._fields:
        values = {i: getattr(x, k) for i, x in valid.items() if getattr(x, k) is not None}
        summary[f"median_{k}"] = _median(list(values.values()))
        worst = min(values, key=values.get, default=None)
        summary[f"worst_{k}"] = values.get(worst)
        summary[f"worst_{k}_offset"] = worst
        if k == "sharpe":
            summary["sharpe_count"] = len(values)
    return summary


def _deltas(left, right):
    total = [x.total-y.total for x, y in zip(left, right, strict=True)]
    drawdown = [x.drawdown-y.drawdown for x, y in zip(left, right, strict=True)]
    better = sum(t > 0 and d > 0 for t, d in zip(total, drawdown, strict=True))
    worst = min((x.drawdown for x in left), default=None)
    baseline = min((x.drawdown for x in right), default=None)
    return dict(
        median_total=_median([x.total for x in left]),
        old_median_total=_median([x.total for x in right]),
        median_drawdown=_median([x.drawdown for x in left]),
        old_median_drawdown=_median([x.drawdown for x in right]),
        median_total_delta=_median(total), median_drawdown_delta=_median(drawdown),
        better_total=sum(t > 0 for t in total), better_drawdown=sum(d > 0 for d in drawdown),
        double=better, at_least_11=better >= REQUIRED,
        worst_drawdown=worst, old_worst_drawdown=baseline,
        tail_ok=worst >= baseline if left else None,
    )


def _pairs(groups, name, interval, supplemental, old_interval):
    accounts = {}
    for stress in FLAGS:
        left = groups[name, interval, supplemental, stress]
        right = groups["old", old_interval, supplemental, stress]
        accounts[stress] = {
            i: (left[i], right[i]) for i in OFFSETS
            if isinstance(left[i], _Success) and isinstance(right[i], _Success)
        }
    shared = accounts[False].keys() & accounts[True].keys()
    for stress, matched in accounts.items():
        for common in FLAGS:
            offsets = [i for i in matched if not common or i in shared]
            yield dict(
                name=name, interval=interval, supplemental=supplemental, stress=stress,
                old_interval=old_interval, common_fees=common, paired=len(offsets),
                paired_offsets=",".join(map(str, offsets)),
                **_deltas([matched[i][0] for i in offsets], [matched[i][1] for i in offsets]),
            )


def describe(rows, *, names):
    """Summarize one common calendar. Pair by actual offset, never offset modulo cadence.

    Call independently per window. Values are ratios, drawdowns are signed, and all
    signed changes are candidate minus old. JSON serialization uses default=str.
    """
    groups, blocks, pairs = [], [], []
    # Upstream metrics have 28 significant digits. Never silently round a close call.
    with localcontext(prec=128) as ctx:
        ctx.traps[Inexact] = True
        try:
            grid = _grid(rows, names)
            for (name, interval, supplemental, stress), accounts in grid.items():
                key = dict(name=name, interval=interval, supplemental=supplemental, stress=stress)
                groups.append(_group(accounts, key, blocks))
                if stress:
                    continue  # Both fee cases are handled together.
                for old_interval in INTERVALS:
                    if old_interval < interval or (name == "old" and old_interval == interval):
                        continue
                    pairs.extend(_pairs(grid, name, interval, supplemental, old_interval))
        except DecimalException as exc:
            raise ValueError("account metric exceeds exact numeric range") from exc
    return dict(
        version=VERSION, plan=PLAN, research_only=True, automatic_promotion=False,
        offsets=list(OFFSETS), required_double=REQUIRED, groups=groups, blocks=blocks, pairs=pairs,
    )
