"""Cross matched closing/opening selections and budgets. Research-only decomposition."""

import json
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal

from scripts.research import (
    challenge_stock_label_continuity as labels,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_rejection_factors as study,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.dynamic_stock_universe import SelectionPath

CLOSE = "matched_close"
OPEN = "next_open"
ARMS = (CLOSE, "names_only", "budget_only", OPEN)


def schedule(path):
    weights = defaultdict(dict)
    for signal in path.signals:
        book = weights[signal.signal_date]
        if signal.symbol in book or signal.target_weight < 0:
            raise ValueError("duplicate or negative target")
        book[signal.symbol] = signal.target_weight
    dates = list(weights)
    if not dates or dates != sorted(dates):
        raise ValueError("unexpected signal chronology")
    result = {}
    for day, book in weights.items():
        chosen = {s for s, w in book.items() if w}
        total = sum(book.values(), Decimal(0))
        if (
            len(chosen) != 20 or total not in (1, study.SCALE)
            or any(book[s] * 20 != total for s in chosen)
        ):
            raise ValueError("unexpected top twenty budget")
        result[day] = total, chosen
    return result


def cross(paths):
    """Keep each source list's own exits. Only the common positive target weight changes."""
    books = {k: schedule(paths[k]) for k in (CLOSE, OPEN)}
    if books[CLOSE].keys() != books[OPEN].keys():
        raise ValueError("different rebalance dates")

    def mix(names, budget):
        return SelectionPath(signals=[
            replace(s, target_weight=books[budget][s.signal_date][0] / 20)
            if s.target_weight else s for s in paths[names].signals
        ])

    crossed = {
        CLOSE: paths[CLOSE], "names_only": mix(OPEN, CLOSE),
        "budget_only": mix(CLOSE, OPEN), OPEN: paths[OPEN],
    }
    changes = []
    for day, (base, a) in books[CLOSE].items():
        target, b = books[OPEN][day]
        if base != target or a != b:
            changes.append(dict(day=day, budget=[base, target], replacements=len(a-b)))
    return crossed, changes


def effects(a, b, c, d):
    """Differences in net return at a fixed initial capital. Do not add subperiod returns."""
    names, budget, total = b - a, c - a, d - a
    return dict(
        names=names, budget=budget, interaction=total-names-budget, total=total,
        names_at_open_budget=d-c, budget_at_open_names=d-b,
    )


def decompose(reports, cash):
    if cash <= 0 or set(reports) != set(ARMS):
        raise ValueError("requires all four accounts and positive capital")
    blocked = {k: r["blocked"] for k, r in reports.items() if "blocked" in r}
    if blocked:
        return dict(blocked=blocked)
    arms = [reports[k] for k in ARMS]
    total = effects(*(a["total"] for a in arms))
    windows = []
    prior = [cash] * 4
    for rows in zip(*(a["periods"] for a in arms), strict=True):
        if len({(r["start"], r["end"]) for r in rows}) != 1:
            raise ValueError("misaligned valuation periods")
        current = [r["end_equity"] for r in rows]
        parts = effects(*((x-y)/cash for x, y in zip(current, prior, strict=True)))
        windows.append(dict(start=rows[0]["start"], end=rows[0]["end"], **parts))
        prior = current
    if not windows or any(
        sum(w[k] for w in windows) != value for k, value in total.items()
    ) or any(x/cash-1 != a["total"] for x, a in zip(prior, arms, strict=True)):
        raise ValueError("terminal wealth reconciliation failed")
    return dict(**total, windows=windows)


def experiment(con, store, period):
    inputs, paths, windows = labels.prepare(con, store, period)
    arms, changes = cross(paths)
    accounts = {
        name: portfolios.evaluate(con, arm, windows, scenarios=study.SCENARIOS)
        for name, arm in arms.items()
    }
    results = {
        s: decompose(
            {name: a[s] for name, a in accounts.items()},
            Decimal(inputs["execution"]["initial_cash"]),
        ) for s in study.SCENARIOS
    }
    if inputs["control_sha256"] != replay.control_digest(con, period.history, period.end):
        raise ValueError("control inputs changed")
    return dict(
        test=inputs["test"], days=inputs["days"], control_sha256=inputs["control_sha256"],
        training_sha256=replay.digest(inputs), changes=changes, execution=inputs["execution"],
        targets_sha256={k: replay.digest(v.signals) for k, v in arms.items()},
        accounts=accounts, effects=results,
    )


def run():
    report = labels.run(evaluate=experiment)
    report.pop("comparisons")
    return dict(report, arms=ARMS, experiment="matched_labels_names_and_budgets")


if __name__ == "__main__":
    print(json.dumps(
        run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
