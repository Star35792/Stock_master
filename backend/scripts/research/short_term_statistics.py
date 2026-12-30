"""Short-horizon cross sections. All price changes and cost hurdles are in basis points."""

from calendar import monthrange
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal as D
from statistics import mean, median
from typing import NamedTuple

from scripts.research.mixed_cash_orders import HUAXIN, quote

HORIZONS = (1, 5, 10)
GROUPS = ("P", "L", "T", "W", "R", "Q", "C", "M")
MIN_LABELS = 10
BP = D(10_000)
QUIET = D("-0.2")


class Signal(NamedTuple):
    symbol: str
    liquidity: D
    vol: D
    m60: D | None
    m20: D | None
    reversal: D | None
    volume: D | None


class Endpoint(NamedTuple):
    price: D | None
    bands: bool | None
    risk: bool | None
    normal: bool | None


@dataclass
class Label:
    valid: int = 0
    full_bands: int = 0
    direction_risk: int = 0
    status_risk: int = 0
    total: D = D()

    @property
    def average(self):
        return self.total/self.valid if self.valid >= MIN_LABELS else None


@dataclass
class Day:
    day: date
    broad: bool
    sizes: Counter
    labels: dict[tuple[str, int], Label]
    advances: int
    declines: int


def cohorts(rows):
    """Only completed-close fields are accepted. No sort on subsequent observations."""
    if not rows or len({r.symbol for r in rows}) != len(rows):
        raise ValueError("empty or duplicated signal day")
    ordered = sorted(rows, key=lambda r: (-r.liquidity, r.symbol))
    liquid = ordered[:(4*len(rows)+4)//5]
    pool = [r for r in liquid if None not in r and r.vol > 0]
    if not pool:
        raise ValueError("no complete signal data")
    cutoff = median(r.vol for r in pool)
    trend = [r for r in pool if r.vol <= cutoff and r.m60 > 0]
    momentum = {
        r.symbol for r in sorted(trend, key=lambda r: (r.reversal, r.symbol))[:(len(trend)+4)//5]
        if r.reversal < 0
    }
    groups = {}
    for r in pool:
        keys = ["P"]
        if r.reversal > 0:
            keys.append("W")
        if r.vol <= cutoff:
            keys.append("L")
            if r.m60 > 0:
                keys.append("T")
                if r.reversal > 0:
                    keys.extend(("R", "Q" if r.volume < QUIET else "C"))
                if r.symbol in momentum:
                    keys.append("M")
        groups[r.symbol] = keys
    broad = 2*sum(r.m20 > 0 for r in pool) > len(pool)
    return groups, broad, Counter(eligible=len(rows), liquid=len(liquid), complete=len(pool))


def observe(labels, groups, close, entry, exits):
    if entry.price is None:
        return
    for h, end in [(0, entry), *zip(HORIZONS, exits, strict=True)]:
        if end.price is None:
            continue
        change = (end.price/(close if h == 0 else entry.price)-1)*BP
        covered = entry.bands and end.bands
        risk = covered and (entry.risk or end.risk)
        bad_status = not (entry.normal and end.normal)
        for key in groups:
            label = labels[key, h]
            label.valid += 1
            label.full_bands += int(covered)
            label.direction_risk += int(risk)
            label.status_risk += int(bad_status)
            label.total += change


def section(day, rows):
    groups, broad, counts = cohorts([Signal(*r[1:8]) for r in rows])
    labels = {(g, h): Label() for g in GROUPS for h in (0, *HORIZONS)}
    sizes = Counter(key for keys in groups.values() for key in keys)
    up = down = 0
    for row in rows:
        if row[1] in groups:
            if row[9] is None:
                raise ValueError("incomplete breadth")
            up += row[9] > 0
            down += row[9] < 0
            entry, *exits = [Endpoint(*row[i:i+4]) for i in range(10, len(row), 4)]
            observe(labels, groups[row[1]], row[8], entry, exits)
    return Day(day, broad, sizes, labels, up, down), counts


def month_after(day):
    year, month = day.year+int(day.month == 12), day.month % 12 + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def spans(calendar, horizon):
    pairs = list(zip(calendar[:-horizon], calendar[horizon:], strict=True))
    return dict(
        entries=len(pairs), beyond_month=sum(right > month_after(left) for left, right in pairs),
        longest_days=max((right-left).days for left, right in pairs),
    )


def cost(start, end, stress):
    """Equal notional reference, never a net return or an executable share allocation."""
    def charge(side, day):
        return quote(
            stress, "600000.SH", day, side, D("12.50"), 500, tariffs=HUAXIN,
        ).total_cost

    return (charge("buy", start)+charge("sell", end))*BP/6250


def rounded(value):
    return value.quantize(D("0.0001")) if value is not None else None


def avg(values):
    return rounded(mean(values)) if values else None


def hac(values, lag=20):
    """Bartlett long-run variance of a mean. Keep missing sessions on the index grid."""
    if len(values) < 2:
        return None
    center = mean(values.values())
    errors = {i: x-center for i, x in values.items()}
    variance = sum(x*x for x in errors.values())
    for k in range(1, lag+1):
        pairs = sum(x*errors.get(i-k, D()) for i, x in errors.items())
        variance += 2*pairs*(lag+1-k)/(lag+1)
    half = D("1.96")*variance.sqrt()/len(errors)
    return [rounded(center-half), rounded(center+half)]


def describe(daily, group, h):
    labels = [d.labels[group, h] for d in daily]
    observed = [r.average for r in labels if r.average is not None]
    return dict(
        days=len(observed), bps=avg(observed), positive=sum(x > 0 for x in observed),
        **{k: sum(getattr(r, k) for r in labels) for k in asdict(Label()) if k != "total"},
    )


def profile(daily, group):
    counts = [d.sizes[group] for d in daily]
    return dict(
        signals=sum(counts), empty=counts.count(0), below_ten=sum(n < MIN_LABELS for n in counts),
        median=median(counts), labels={h: describe(daily, group, h) for h in (0, *HORIZONS)},
    )


def comparison(daily, a, b, horizon, indices):
    pairs = {}
    for i in indices:
        x = daily[i].labels[a, horizon].average
        y = daily[i].labels[b, horizon].average
        if x is not None and y is not None:
            pairs[i] = x-y
    return dict(
        n=len(pairs), diff=avg(list(pairs.values())), positive=sum(x > 0 for x in pairs.values()),
        a=avg([daily[i].labels[a, horizon].average for i in pairs]),
        b=avg([daily[i].labels[b, horizon].average for i in pairs]),
    ), pairs


def primary(daily, calendar, indices):
    summary, pairs = comparison(daily, "Q", "C", 5, indices)
    for stress, name in enumerate(("base", "stress")):
        costs = [cost(calendar[i+1], calendar[i+6], bool(stress)) for i in pairs]
        summary[name] = avg(costs)
    return summary, pairs


def summarize(calendar, daily):
    if [x.day for x in daily] != calendar[:-(1+max(HORIZONS))]:
        raise ValueError("silent time-series gap")
    indices = range(len(daily))
    main, pairs = primary(daily, calendar, indices)
    unmatched = {}
    for group in ("Q", "C"):
        values = [
            d.labels[group, 5].average for i, d in enumerate(daily)
            if i not in pairs and d.labels[group, 5].average is not None
        ]
        unmatched[group] = dict(n=len(values), bps=avg(values))
    unmatched["neither"] = len(daily)-len(pairs)-sum(r["n"] for r in unmatched.values())
    years = sorted({d.day.year for d in daily})
    annual = {
        y: primary(daily, calendar, [i for i in indices if daily[i].day.year == y])[0]
        for y in years
    }
    phased = {
        k: primary(daily, calendar, range(k, len(daily), 5))[0] for k in range(5)
    }
    regimes = {}
    for flag in (True, False):
        subset = [d for d in daily if d.broad == flag]
        regimes["broad" if flag else "weak"] = dict(
            dates=len(subset), q=profile(subset, "Q") if subset else None,
            pool=describe(subset, "P", 5),
        )
    return dict(
        labels="open-to-open bp, 0 = signal close to next open, gross diagnostic only",
        first=daily[0].day, last=daily[-1].day, days=len(daily), tail=len(calendar)-len(daily),
        spans={h: spans(calendar, h) for h in (*HORIZONS, 20)},
        groups={g: profile(daily, g) for g in GROUPS}, regimes=regimes,
        primary=main, hac95=hac(pairs), years=annual, phases=phased, unmatched=unmatched,
        contrasts={
            a+"-"+b: {h: comparison(daily, a, b, h, indices)[0] for h in HORIZONS}
            for a, b in (("Q", "C"), ("W", "P"), ("L", "P"), ("T", "L"), ("R", "T"), ("M", "T"))
        },
    )
