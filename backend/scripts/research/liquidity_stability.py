"""Evaluate the registered comparisons and separate net selection from size/timing effects."""

from decimal import Decimal as D
from statistics import mean

from scripts.research import liquidity_factors as study, liquidity_verify as verify

p, offsets = verify.p, study.run.OFFSETS
PHASES = tuple(tuple(i for i in offsets if i % 5 == day) for day in range(5))


def gains(periods, candidate, parent, sup, fee):
    def change(t, ids=offsets):
        return p.pair(t, candidate, parent, sup, fee, ids)["total"]

    def count(values):
        return sum(x is not None and x > 0 for x in values)

    parts = [change(t) for t in periods[1:]]
    phases = [change(periods[0], ids) for ids in PHASES]
    overall = change(periods[0])
    return dict(
        delta=overall, windows=parts, positive_windows=count(parts),
        phases=phases, positive_phases=count(phases),
    )


def effect(rows, policy, matched, parent, sup, fee):
    """All differences are means on the same offsets, net yuan per account."""
    ids = p.sample(rows, (policy, matched, parent), sup, fee)
    if not ids:
        return dict(n=0)

    def avg(name, measure):
        return mean(rows[name, sup, fee, i][measure] for i in ids)

    stock = avg(policy, "gross")-avg(parent, "gross")
    savings = avg(parent, "charges")-avg(policy, "charges")
    pick = avg(policy, "final")-avg(matched, "final")
    fewer = avg(matched, "final")-avg(parent, "final")
    total = avg(policy, "final")-avg(parent, "final")
    if any(abs(x-total) > D("0.000001") for x in (pick+fewer, stock+savings)):
        raise ValueError("cash contributions failed to reconcile")
    return dict(
        n=len(ids), offsets=ids, selection=pick, count_and_timing=fewer, gross=stock,
        savings=savings, total=total, exposure=avg(policy, "exposure")-avg(parent, "exposure"),
    )


def assess(periods, pool, rule):
    if pool not in study.POOLS or rule not in study.RULES or len(periods) != 7:
        raise ValueError("unknown experiment or missing windows")
    parent, alone = "L"+pool, "B"+pool+rule
    candidate, matched = parent+rule, "M"+pool+rule
    checks = {
        b: p.gate(periods[0], candidate, b) for b in (parent, matched, alone)
    }
    cases = {}
    for sup in (False, True):
        outputs = {f: gains(periods, candidate, parent, sup, f) for f in study.sim.book.FEES}
        base, free = outputs["base"], outputs["F"]["delta"]
        cases["supplemental" if sup else "strict"] = dict(
            **outputs, stable=base["positive_windows"] >= 4 and base["positive_phases"] >= 4
            and free is not None and free >= 0,
            attribution=effect(periods[0], candidate, matched, parent, sup, "base"),
        )
    return dict(
        policy=candidate, checks=checks, cases=cases,
        standalone=p.gate(periods[0], alone, "B"+pool),
        passed=all(v["passed"] for v in checks.values()) and all(
            x["stable"] for x in cases.values()
        ),
    )


def verdict(periods):
    decisions = {}
    for j in study.RULES:
        items = [assess(periods, u, j) for u in study.POOLS]
        decisions[j] = dict(
            groups=items, transferable=all(item["passed"] for item in items),
        )
    return decisions
