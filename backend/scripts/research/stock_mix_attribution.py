"""Reconcile the matched-exposure mix term to target dates and actual holdings."""

from collections import defaultdict
from decimal import Decimal, localcontext

from scripts.research.replay_dynamic_stock_pool import digest
from scripts.research.stock_exposure_attribution import link_weights

LEGS = ("overnight", "intraday")
EPSILON = Decimal("1e-35")


def rosters(signals):
    """Exit-only dates must clear the target roster, even without a subsequent sale."""
    targets = {}
    for signal in signals:
        names = targets.setdefault(signal.signal_date, set())
        if signal.target_weight > 0:
            names.add(signal.symbol)
    return targets


def category(symbol, own, other, side):
    if symbol not in own:
        return "off_target"
    return "shared" if symbol in other else side


def centered_leg(a, b, left, right, offset):
    """Reconcile each account before removing the common return from its holdings."""
    if offset == 0:
        pa, ga, pb, gb = a.prior_value, a.overnight_pnl, b.prior_value, b.overnight_pnl
    else:
        pa, ga, pb, gb = a.invested_open, a.intraday_pnl, b.invested_open, b.intraday_pnl
    for section, principal, pnl in ((left, pa, ga), (right, pb, gb)):
        if (
            sum(v[offset] for v in section.values()) != principal
            or sum(v[offset + 1] for v in section.values()) != pnl
            or any(v[offset] < 0 or (not v[offset] and v[offset + 1]) for v in section.values())
        ):
            raise ValueError("unreconciled symbol exposure or P&L")
    if not pa or not pb:
        return []
    matched = min(pa / a.before, pb / b.before)
    reference = (ga / pa + gb / pb) / 2
    rows = []
    for side, section, principal, sign in (
        ("base_only", left, pa, -1),
        ("trial_only", right, pb, 1),
    ):
        for symbol, values in sorted(section.items()):
            capital = values[offset]
            if capital:
                relative = values[offset + 1] - capital * reference
                rows.append((side, symbol, sign * matched * relative / principal))
    if abs(sum(v for _, _, v in rows) - matched * (gb / pb - ga / pa)) > EPSILON:
        raise ValueError("unreconciled daily mix")
    return rows


def _summarize(rows, key):
    totals = defaultdict(lambda: [Decimal(), Decimal()])
    for (signal, symbol, role), values in rows.items():
        entry = totals[key(signal, symbol, role)]
        for i in range(2):
            entry[i] += values[i]
    return {k: dict(overnight=v[0], intraday=v[1], mix=sum(v)) for k, v in sorted(totals.items())}


def explain(base, trial, base_signals, trial_signals, effects, *, details=False):
    """The open following a signal changes targets only for the new intraday leg."""
    targets_a, targets_b = rosters(base_signals), rosters(trial_signals)
    legs_a, legs_b = base["legs"], trial["legs"]
    if targets_a.keys() != targets_b.keys() or not targets_a.keys() <= {d.day for d in legs_a}:
        raise ValueError("unpaired target dates")
    rows = defaultdict(lambda: [Decimal(), Decimal()])
    active = previous = None
    with localcontext() as ctx:
        ctx.prec = 48
        for a, b in zip(legs_a, legs_b, strict=True):
            if a.day != b.day or (previous and previous >= a.day):
                raise ValueError("unpaired or unsorted holding dates")
            link = sum(link_weights(legs_a, legs_b, a, b)) / 2
            left, right = base["symbol_legs"][a.day], trial["symbol_legs"][a.day]
            for i in range(2):
                if i == 1 and previous in targets_a:
                    active = previous
                contributions = centered_leg(a, b, left, right, 2 * i)
                if contributions and active is None:
                    raise ValueError("holding before any effective target")
                for side, symbol, value in contributions:
                    own, other = targets_a[active], targets_b[active]
                    if side == "trial_only":
                        own, other = other, own
                    role = category(symbol, own, other, side)
                    rows[active, symbol, role][i] += link * value
            previous = a.day
        by_role = _summarize(rows, lambda d, s, r: r)
        by_signal = _summarize(rows, lambda d, s, r: d)
        by_symbol = _summarize(rows, lambda d, s, r: s)
        for split in (by_role, by_signal, by_symbol):
            for leg in LEGS:
                total = sum(x[leg] for x in split.values())
                if abs(total - effects["components"][leg + "_mix"]) > EPSILON:
                    raise ValueError("symbol effects differ from linked mix")
        entries = [
            dict(
                signal=day,
                symbol=symbol,
                role=role,
                overnight=values[0],
                intraday=values[1],
                mix=sum(values),
            )
            for (day, symbol, role), values in sorted(rows.items())
        ]

        def extremes(field):
            series = sorted(entries, key=lambda row: row[field])
            return dict(
                worst=[row for row in series if row[field] < 0][:5],
                best=[row for row in reversed(series) if row[field] > 0][:5],
            )

        result = dict(
            rows=len(entries),
            rows_sha256=digest(entries),
            by_role=by_role,
            by_signal=[dict(signal=d, **v) for d, v in by_signal.items()],
            negative=sum(row["mix"] < 0 for row in entries),
            positive=sum(row["mix"] > 0 for row in entries),
            extremes={field: extremes(field) for field in (*LEGS, "mix")},
        )
        if details:
            result.update(entries=entries, by_symbol=by_symbol)
        return result
