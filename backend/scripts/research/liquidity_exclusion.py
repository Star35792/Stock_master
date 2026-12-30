"""Recompute the complete close cross-section with and without dated brokers. Offline only."""

from collections import Counter, deque
from datetime import date
from typing import NamedTuple

from scripts.research import short_signal_panel as panel

screen, digest = panel.screen, panel.digest
SECTOR = "证券Ⅱ"
PLAN = "20261229-2345-liquidity-exclusion-plan.md"
PLAN_SHA = "be2cdf82152079e765eab0d7237d5f6f41d070927d54b04f341ca6dad9a99014"
TAG = "liquidity-exclusion"
ANCHORS = ("B", "L", "ML")
ARMS = ("LV", "BN", "LN", "MN")
PAIRS = (
    ("LV", "L"), ("LN", "L"), ("LN", "LV"), ("LN", "BN"), ("LN", "MN"),
    ("B", "ML"), ("L", "B"), ("L", "ML"), ("BN", "B"),
)


class Frame(NamedTuple):
    day: date
    name: str
    queue: tuple
    evidence: dict
    trend: dict

    def candidates(self, name):
        if name != self.name:
            raise ValueError("wrong entry policy")
        return self.queue


def frame(name, source, picks):
    if len(picks) > panel.LIMIT or len({x.symbol for x in picks}) != len(picks):
        raise ValueError("invalid shortlist")
    for p in picks:
        e = source.evidence[p.symbol]
        if e.industry != p.industry or e.m20 <= 0 or (name not in ANCHORS and e.industry == SECTOR):
            raise ValueError("inconsistent rank, trend or sector")
    return Frame(source.day, name, tuple(picks), source.evidence, source.trend)


def select(full, reduced, rows):
    del rows
    result = {n: frame(n, full, full.candidates(n)) for n in ANCHORS}
    result["LV"] = frame("LV", full, [p for p in result["L"].queue if p.industry != SECTOR])
    for n, rule in zip(("BN", "LN", "MN"), ANCHORS, strict=True):
        result[n] = frame(n, reduced, reduced.candidates(rule))
    return result


class WithoutBrokers(NamedTuple):
    listings: object
    labels: dict

    def admits(self, symbol, day):
        # Apply before the top-80% cut. Do NOT drop trend observations on a reclassification.
        return self.labels.get(symbol) != SECTOR and self.listings.admits(symbol, day)


def screen_day(day, rows, labels, histories, universe, with_full):
    result = {}
    scopes = {"ex": WithoutBrokers(universe, labels)}
    if with_full:
        scopes["all"] = universe
    for key, scope in scopes.items():
        result[key] = panel.section(day, rows, labels, histories[key], scope)
    return result


def breadth(frames, names):
    counts = Counter()
    for name in names:
        queue = frames[name].queue
        counts[name] += len(queue)
        counts[name+"_flat"] += not queue
        counts[name+"_brokers"] += sum(x.industry == SECTOR for x in queue)
    for a, b in PAIRS:
        if a in names and b in names:
            x = {p.symbol for p in frames[a].queue}
            y = {p.symbol for p in frames[b].queue}
            counts[a+"_"+b+"_overlap"] += len(x & y)
    return counts


def build(data, expected, *, with_full=True, choose=select, width=screen.BLOCK):
    """A single as-of input stream. Only a bounded history of selected tickers is retained."""
    with screen.connect(data) as con:
        calendar = screen.calendar(con)
        sample = calendar[screen.HISTORY:]
        con.execute("""
            CREATE VIEW control.market.security_industry_history
            AS FROM lake.market.security_industry_history
        """)
        starts, stops, sector_hash = panel.industries._industries(con, sample)
        universe = screen.scope.catalog(con)
    if (sector_hash != expected["industry"] or digest(sample) != expected["calendar"]
            or universe.sha256 != expected["universe"] or screen.pv.VERSION != expected["pv"]):
        raise ValueError("different classification, dates, listings or factor implementation")
    keys = ("ex", "all") if with_full else ("ex",)
    histories = {k: deque(maxlen=panel.TRACK) for k in keys}
    counts, hashes = {k: Counter() for k in keys}, {k: [] for k in keys}
    labels, tape, coverage, choices = {}, {}, Counter(), []
    for lo in range(0, len(sample), width):
        block = sample[lo:lo+width]
        with screen.connect(data) as con:
            screen.replay.set_market_dates(con, calendar[lo], block[-1])
            screen.pv.build_history(con, break_ambiguous_actions=True, ordered_market=True)
            stream = panel.observations(con, block[0], block[-1])
            for d, (day, group) in zip(block, stream, strict=True):
                if d != day:
                    raise ValueError("factor day mismatch")
                i = len(tape)
                for s in stops[i]:
                    labels.pop(s)
                for s, value in starts[i]:
                    if s in labels:
                        raise ValueError("multiple simultaneous classifications")
                    labels[s] = value
                rows = list(group)
                items = screen_day(day, rows, labels, histories, universe, with_full)
                for k, (close, census, stamp) in items.items():
                    counts[k].update(census)
                    hashes[k].append((d, stamp, digest(close)))
                frames = choose(items["all"][0] if with_full else None, items["ex"][0], rows)
                coverage.update(breadth(frames, tuple(frames)))
                choices.append((day, {k: f.queue for k, f in frames.items()}))
                tape[day] = frames
        print("screen", block[-1], len(tape), flush=True)
    signals = {k: digest(v) for k, v in hashes.items()}
    if list(tape) != sample or (with_full and (
        counts["all"] != expected["census"] or signals["all"] != expected["signals"]
    )):
        raise ValueError("different original selection paths")
    return tape, dict(
        signals=signals, census=counts, breadth=coverage, queues=digest(choices),
        industry=sector_hash, universe=universe.sha256, calendar=digest(sample),
    )
