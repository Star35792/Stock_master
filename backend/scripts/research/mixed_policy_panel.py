"""One verified stream for stock shortlists and market breadth. No account data."""

from dataclasses import asdict, dataclass
from types import MappingProxyType

from scripts.research import (
    main_board_price_queues as stock,
    mixed_equity_policy as equity,
    mixed_timing_policy as timing,
    replay_mixed_breadth as prior,
)

VERSION = "mixed_selection_and_timing_closes_v1"
SOURCE = "bfcf771bcb7f779d4aab047d519e97ae0d9056634c69eb1757aad896939d65e2"
digest = stock.digest


@dataclass(frozen=True, slots=True)
class Close:
    original: MappingProxyType
    alternatives: MappingProxyType
    signal: timing.Signal

    def values(self):
        """The market loader sees candidate securities only, never breadth counts."""
        return (*self.original.values(), *self.alternatives.values())


def prepare(day, stocks, *, verify=False):
    original, _ = stock.day(stocks, verify=verify)
    other = equity.day(stocks, original["income"])
    return Close(
        MappingProxyType(original), MappingProxyType(other), timing.observe(day, stocks),
    )


def _identity(queue):
    return tuple((p.symbol, p.industry, p.z) for p in queue)


def evidence(days, closes):
    """No target amounts or future positions enter the daily digests."""
    if list(closes) != list(days):
        raise ValueError("missing or reordered selection days")
    projections = {name: [] for name in (*stock.ARMS, *equity.ARMS)}
    counts = {name: 0 for name in projections}
    changed, signals = 0, []
    for day in days:
        item = closes[day]
        if (
            not isinstance(item, Close) or item.signal.day != day
            or tuple(item.original) != stock.ARMS or tuple(item.alternatives) != equity.ARMS
        ):
            raise ValueError("different selection day or missing shortlist")
        signals.append(asdict(item.signal))
        for name, queue in zip(projections, item.values(), strict=True):
            if (
                not isinstance(queue, tuple) or len(queue) > stock.LIMIT
                or any(p.source != name or p.score is not None for p in queue)
                or len({p.symbol for p in queue}) != len(queue)
            ):
                raise ValueError("invalid original or alternative stock candidate")
            counts[name] += len(queue)
            projections[name].append((day, digest(stock._projection(queue))))
        first = _identity(item.original["income"])
        other = _identity(item.alternatives["inc_round"])
        if set(first) != set(other):
            raise ValueError("industry rotation changed the admitted stocks")
        changed += first != other
    return dict(
        version=VERSION, selection=equity.VERSION, timing=timing.VERSION, source=SOURCE,
        calendar=digest(days), sessions=len(days), counts=counts, rotated_days=changed,
        shortlists={n: digest(p) for n, p in projections.items()}, signals_sha256=digest(signals),
    )


def build(h, *, progress=None):
    """Stream in strict date order. Retain only small queues and aggregate counts."""
    expected = h.days[-stock.panel.venue.SAMPLE:]
    closes = {}

    def observe(day, stocks):
        i = len(closes)
        if i >= len(expected) or day != expected[i] or day in closes:
            raise ValueError("misaligned stock and timing observation")
        closes[day] = prepare(day, stocks, verify=i % 60 == 0 or i == len(expected)-1)

    source = stock.panel.stream(h, observe, progress=progress)
    proof = evidence(expected, closes)
    original = prior.third_control()["rules"]["panel"]
    if (
        digest(source) != SOURCE or digest(original) != prior.PANEL
        or digest(original["panel"]) != SOURCE or source["calendar_sha256"] != proof["calendar"]
        or any(
            proof["shortlists"][name] != original["arms"][name]["after_sha256"]
            or proof["counts"][name] != original["arms"][name]["after"]
            for name in stock.ARMS
        )
    ):
        raise ValueError("source panel or original stock candidates changed")
    # On this verified release there are no zero-volatility rows. For a liquid stock,
    # lagged_60 also certifies the complete trailing panel required by the old pool.
    eligible = original["daily_counts"].index("eligible")
    for day, (stamp, counts, *_) in zip(expected, original["daily"], strict=True):
        if str(day) != stamp or counts[eligible] != closes[day].signal.paired:
            raise ValueError("timing breadth not measured on the historical eligible universe")
    return MappingProxyType(closes), proof
