"""Paired summaries for the preregistered short-horizon accounts. No fitting or trading."""

from collections import Counter
from decimal import Decimal as D
from itertools import product
from statistics import median

from scripts.research import short_signal_replay as run

TRIALS = run.panel.SINGLES+run.panel.JOINT
CONTROL = run.legacy.audit.CONTROL
PAIRS = (
    ("L", "B"), ("L", "ML"), ("I", "B"), ("I", "MI"),
    ("LI", "B"), ("LI", "MLI"), ("LI", "L"), ("LI", "I"),
    ("XL", "L"), ("XI", "I"), ("XLI", "LI"),
)
CONTEXT = tuple(product(run.PRIMARY, CONTROL))
CORE = ("total", "drawdown", "sharpe")
MEASURES = CORE + (
    "cagr", "exposure", "flat_days", "turnover", "friction", "tax", "trades", "stock_gross",
    "final", "gross", "price_pnl", "charges", "impact", "commission",
)
COSTS = ("base", "stress")
CASES = tuple(product((False, True), COSTS))
THRESHOLD = 11


def center(series):
    valid = [D(n) for n in series if n is not None]
    return median(valid) if valid else None


def valid(row):
    return not row.get("blocked") and not row.get("overdue")


def annotate(row):
    """Preserve incomplete rows, but never impute their return, volatility or cost."""
    if not valid(row):
        return row
    result = row.copy()
    for k in MEASURES:
        if k in result and result[k] is not None:
            result[k] = D(result[k])
    charges = result["friction"]+result["tax"]
    equity = result["final"]
    gross = equity+charges-run.book.ledger.INITIAL
    result.update(
        charges=charges, gross=gross, price_pnl=gross-result["stock_gross"],
        impact=D(row["fees"]["impact"]), commission=D(row["fees"]["commission"]),
    )
    if (sum(map(D, row["fees"].values()), D()) != result["friction"]
            or equity != (1+result["total"])*run.book.ledger.INITIAL):
        raise ValueError("fee or equity mismatch")
    return result


def table(section, archived=None):
    """Key by account, never by list order. Reject missing pathways before filtering."""
    rows = section["accounts"].copy()
    expected = set(product(TRIALS, (False, True), run.book.FEES, run.OFFSETS))
    if archived is not None:
        if any(section[k] != archived[k] for k in run.legacy.CALENDAR):
            raise ValueError("unpaired history")
        rows.extend(
            dict(row, fee="stress" if row["stress"] else "base")
            for row in archived["accounts"] if row["interval"] == 60
        )
        expected.update(product(CONTROL, (False, True), COSTS, run.OFFSETS))
    keys = [(r["name"], r["supplemental"], r["fee"], r["offset"]) for r in rows]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("missing or duplicated account")
    return {key: annotate(row) for key, row in zip(keys, rows, strict=True)}


def absolute(rows, name, sup, fee):
    all_rows = [rows[name, sup, fee, i] for i in run.OFFSETS]
    complete = [r for r in all_rows if valid(r)]
    bad = [r for r in all_rows if not valid(r)]
    out = {k: center(r[k] for r in complete) for k in MEASURES}
    out.update(
        n=len(complete), missing_sharpe=sum(r["sharpe"] is None for r in complete),
        worst=min((r["drawdown"] for r in complete), default=None),
        worst_return=min((r["total"] for r in complete), default=None),
        best_return=max((r["total"] for r in complete), default=None),
        positive=sum(r["total"] > 0 for r in complete),
        late=sum(bool(r.get("overdue")) for r in all_rows),
        stopped=Counter(r["blocked"] for r in bad),
    )
    if name in TRIALS:
        out.update(
            max_days=max((r["audit"].get("max_days", 0) for r in all_rows), default=None),
            mean_hold=center(
                D(r["days_held"])/r["audit"]["bought"]
                for r in complete if r["audit"].get("bought")
            ),
            rejected=center(
                r["audit"]["rejected_buys"]+r["audit"]["rejected_sales"] for r in complete
            ),
            rounds=center(r["audit"].get("bought", 0) for r in complete),
            floor=center(
                D(r["audit"]["minimum_charged"])/r["trades"] for r in complete if r["trades"]
            ),
        )
    return out


def sample(rows, names, sup, fee, offsets=run.OFFSETS):
    """Both impact scenarios share the same offsets. F has a separate denominator."""
    costs = COSTS if fee in COSTS else (fee,)
    return [
        i for i in offsets
        if all(valid(rows[n, sup, f, i]) for n, f in product(names, costs))
    ]


def delta(a, b, key):
    return None if a[key] is None or b[key] is None else a[key]-b[key]


def improved(row):
    return all(row[k] is not None and row[k] > 0 for k in CORE)


def pair(rows, a, b, sup, fee, offsets=run.OFFSETS):
    selected = sample(rows, (a, b), sup, fee, offsets)
    diffs, left, right = {}, {}, {}
    for i in selected:
        x, y = rows[a, sup, fee, i], rows[b, sup, fee, i]
        diffs[i] = {k: delta(x, y, k) for k in MEASURES}
        left[i], right[i] = x["drawdown"], y["drawdown"]
    out = {k: center(z[k] for z in diffs.values()) for k in MEASURES}
    out.update(
        n=len(selected), offsets=selected, wins=[i for i, z in diffs.items() if improved(z)],
        positive=sum(d["total"] > 0 for d in diffs.values()),
        missing_sharpe=sum(d["sharpe"] is None for d in diffs.values()),
        worst_a=min(left.values(), default=None), worst_b=min(right.values(), default=None),
        worst_delta=min(left.values())-min(right.values()) if selected else None,
    )
    return out


def interaction(rows, sup, fee):
    """A four-way difference on the same accounts, not the difference of four medians."""
    ids = sample(rows, run.PRIMARY, sup, fee)
    differences = []
    for i in ids:
        b, liquid, industry, joint = (rows[n, sup, fee, i] for n in run.PRIMARY)
        diff = {}
        for k in MEASURES:
            x, y = delta(joint, liquid, k), delta(industry, b, k)
            diff[k] = None if x is None or y is None else x-y
        differences.append(diff)
    return dict(
        n=len(ids), offsets=ids, positive=sum(r["total"] > 0 for r in differences),
        **{k: center(r[k] for r in differences) for k in MEASURES},
    )


def gate(rows, a, b):
    checks = [pair(rows, a, b, *case) for case in CASES]
    overlap = sorted(set.intersection(*(set(x["wins"]) for x in checks)))
    paired = sorted(set.intersection(*(set(x["offsets"]) for x in checks)))
    late = sum(
        bool(r.get("overdue")) for (name, _, _, _), r in rows.items() if name in (a, b)
    )
    reasons = []
    if any(x["n"] < THRESHOLD for x in checks):
        reasons.append("insufficient")
    if any(x["missing_sharpe"] for x in checks):
        reasons.append("undefined_sharpe")
    if any(not improved(x) for x in checks):
        reasons.append("median")
    if any(x["worst_delta"] is None or x["worst_delta"] < 0 for x in checks):
        reasons.append("worst")
    if len(overlap) < THRESHOLD:
        reasons.append("intersection")
    if late:
        reasons.append("overdue")
    return dict(
        passed=not reasons, reasons=reasons, joint_wins=overlap,
        eligible=paired, late=late, strict_n=checks[0]["n"],
    )


def by_fee(rows, name, sup, high, low):
    """Replay difference. The amount includes any change to quantities or later signals."""
    ids = sample(rows, (name,), sup, "base")
    ids = [i for i in ids if valid(rows[name, sup, "F", i])]
    changes = [
        delta(rows[name, sup, high, i], rows[name, sup, low, i], "total") for i in ids
    ]
    return dict(n=len(ids), total=center(changes), positive=sum(a > 0 for a in changes))


def failure(row):
    """Separate the final classification from the first tradable session beyond the deadline."""
    if valid(row):
        return None
    return dict(
        reason=row["blocked"], assessed=row["failed_on"],
        first_late=min((x[3] for x in row["overdue"]), default=None),
        deadlines=row["overdue"], pending=row["pending"], inventory=row["open_positions"],
    )
