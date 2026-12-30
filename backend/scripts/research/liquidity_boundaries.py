"""Audit exact numerical reproducibility separately from decision equivalence across widths."""

from collections import Counter, deque
from decimal import Context, Decimal as D, localcontext
from pathlib import Path

from scripts.research import liquidity_factors as added

sim, ex, screen = added.sim, added.ex, added.screen
ALTERNATE = 96
COLUMNS = ("date", "symbol", "amount", "vol", "m60", "m20", "reversal", "pressure",
           "prev", "recent", "normal")


def observations(data, days, width):
    sample = days[screen.HISTORY:]
    for lo in range(0, len(sample), width):
        dates = sample[lo:lo+width]
        with screen.connect(data) as con:
            screen.replay.set_market_dates(con, days[lo], dates[-1])
            screen.pv.build_history(con, break_ambiguous_actions=True, ordered_market=True)
            stream = ex.panel.observations(con, dates[0], dates[-1])
            for day, (d, group) in zip(dates, stream, strict=True):
                if day != d:
                    raise ValueError("factor date mismatch")
                yield d, list(group)


def drift(a, b, counts, maxima, examples):
    for left, right in zip(a, b, strict=True):
        if left[:2] != right[:2]:
            raise ValueError("changed cross-section keys")
        if left == right:
            continue
        counts["rows"] += 1
        for k, x, y in zip(COLUMNS, left, right, strict=True):
            if x != y:
                if counts[k] < 4:
                    examples.append((left[0], left[1], k, x, y))
                counts[k] += 1
                if x is None or y is None:
                    counts["null"] += 1
                else:
                    maxima[k] = max(maxima[k], abs(x-y))


def decisions(pools, rows):
    a, b = (pools[k][0] for k in ("all", "ex"))
    frames = ex.select(a, b, rows) | added.select(a, b, rows)
    # Every possible buy queue, plus every trend sign used by the common exit rule.
    queues = {n: [(p.symbol, p.industry) for p in f.queue] for n, f in frames.items()}
    signs = [{s: v > 0 for s, v in close.trend.items()} for close in (a, b)]
    return queues, signs


def inspect():
    with localcontext(Context(prec=28)):
        return compare()


def compare():
    original = sim.original()[0]
    expected = added.reference(original)["factors"]
    data = Path("data").resolve(strict=True)
    if screen.sealed(data) != original["source"]:
        raise ValueError("different frozen lake")
    with screen.connect(data) as con:
        days = screen.calendar(con)
        sample = days[screen.HISTORY:]
        con.execute("""
            CREATE VIEW control.market.security_industry_history
            AS FROM lake.market.security_industry_history
        """)
        starts, stops, sha = ex.panel.industries._industries(con, sample)
        universe = screen.scope.catalog(con)
    if sha != expected["industry"] or universe.sha256 != expected["universe"]:
        raise ValueError("different classifications or listings")
    widths = (screen.BLOCK, ALTERNATE)
    signals = {w: {"all": [], "ex": []} for w in widths}
    selected = {w: [] for w in widths}
    histories = {w: {k: deque(maxlen=ex.panel.TRACK) for k in ("all", "ex")} for w in widths}
    counts, maxima, examples = Counter(), Counter(), []
    labels, mismatches = {}, []
    streams = [observations(data, days, w) for w in widths]
    for i, (day, first, second) in enumerate(zip(sample, *streams, strict=True)):
        if day != first[0] or day != second[0]:
            raise ValueError("unpaired feature dates")
        for s in stops[i]:
            labels.pop(s)
        for s, label in starts[i]:
            if s in labels:
                raise ValueError("ambiguous classification")
            labels[s] = label
        same = first[1] == second[1]
        if not same:
            drift(first[1], second[1], counts, maxima, examples)
            counts["dates"] += 1
        a, b = widths
        base = ex.screen_day(day, first[1], labels, histories[a], universe, True)
        other = ex.screen_day(day, second[1], labels, histories[b], universe, True)
        if base != other:
            counts["panel_dates"] += 1
        for w, items, day_rows in ((a, base, first[1]), (b, other, second[1])):
            for k, (close, _, stamp) in items.items():
                signals[w][k].append((day, stamp, ex.digest(close)))
            selected[w].append((day, ex.digest(decisions(items, day_rows))))
        if selected[a][-1] != selected[b][-1]:
            mismatches.append(day)
        if (i+1) % 120 == 0:
            print("checked", day, counts, maxima, len(mismatches), examples[:2], flush=True)
    hashes = {w: {k: ex.digest(v) for k, v in r.items()} for w, r in signals.items()}
    if hashes[screen.BLOCK] != expected["signals"] or screen.sealed(data) != original["source"]:
        raise ValueError("original 120-day evidence does not reproduce")
    return dict(
        research_only=True, sessions_per_width=len(sample),
        signals=hashes, decisions={w: ex.digest(v) for w, v in selected.items()}, counts=counts,
        maxima=maxima, examples=examples, changed_dates=mismatches, quantum=D("1e-10"),
    )
