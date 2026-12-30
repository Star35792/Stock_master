"""Frozen, close-only main-board tape for the registered liquidity and industry trials."""

from collections import Counter, defaultdict, deque
from datetime import date
from decimal import Decimal as D
from itertools import groupby
from statistics import median
from typing import NamedTuple

from scripts.research import (
    main_board_opportunities as industries,
    main_board_price_queues as ranks,
    short_term_screen as screen,
    short_term_statistics as prior,
)
from scripts.research.mixed_candidate_queue import Pick

VERSION = "short_signals_20261229_v1"
digest = screen.replay.digest
LIMIT = 16
TRACK = 32
SINGLES = ("B", "L", "ML", "I", "MI", "XL", "XI")
JOINT = ("LI", "MLI", "XLI")


class Reading(NamedTuple):
    symbol: str
    industry: str
    amount: D
    volatility: D
    m5: D
    m20: D
    ratio: D


class Evidence(NamedTuple):
    industry: str
    m20: D
    ratio: D
    adjusted: D | None
    shock: D | None
    peers: D
    market: D

    def passes(self, name):
        if name == "L":
            if self.shock is None or self.adjusted is None:
                return None
            return self.ratio > 1 and self.adjusted > 0 and self.shock > 0
        if name == "I":
            return self.m20 > self.peers > max(D(), self.market)
        if name == "LI":
            liquid = self.passes("L")
            return None if liquid is None else liquid and self.passes("I")
        raise ValueError("unknown signal")


class Close(NamedTuple):
    day: date
    queue: tuple[Pick, ...]
    evidence: dict[str, Evidence]
    trend: dict[str, D]

    def candidates(self, name):
        if name == "B":
            return self.queue
        if name not in (*SINGLES, *JOINT):
            raise ValueError("unknown policy")
        signal = name[1:] if name.startswith(("M", "X")) else name
        filtered = tuple(p for p in self.queue if self.evidence[p.symbol].passes(signal))
        return self.queue[:len(filtered)] if name.startswith("M") else filtered


def peer_medians(groups, values):
    """Exact median of at least five OTHER members. Ignore missing values, never fill with 0."""
    result = {}
    for members in groups.values():
        ranked = sorted((values[s], s) for s in members if s in values)
        n = len(ranked)
        if n < 6:
            continue
        lo, hi = (n-2)//2, (n-1)//2
        for i, (_, s) in enumerate(ranked):
            a = ranked[lo+int(i <= lo)][0]
            b = ranked[hi+int(i <= hi)][0]
            result[s] = (a+b)/2
    return result


def scores(rows):
    """Measure both mechanisms independently; use no short list to estimate reference values."""
    counts = Counter(r.industry for r in rows)
    pool = {r.symbol: r for r in rows if (
        r.industry and r.industry.casefold() != industries.UNKNOWN and counts[r.industry] >= 6
    )}
    if not pool or len({r.symbol for r in rows}) != len(rows):
        raise ValueError("empty peer pool or repeated stock")
    n = len(pool)
    if any(r.volatility <= 0 or r.amount <= 0 or r.ratio <= 0 for r in pool.values()):
        raise ValueError("invalid price or activity evidence")
    volatility = ranks.twice_ranks({s: r.volatility for s, r in pool.items()})
    returns = ranks.twice_ranks({s: r.m5 for s, r in pool.items()})
    amounts = ranks.twice_ranks({s: r.amount for s, r in pool.items()})
    cells, sectors = defaultdict(list), defaultdict(list)
    for s, r in pool.items():
        cell = (5*returns[s]//(2*n), 5*volatility[s]//(2*n))
        cells[cell].append(s)
        sectors[r.industry].append(s)
    adjusted = {}
    for members in cells.values():
        if len(members) >= 10:
            center = median(pool[s].ratio for s in members)
            adjusted.update((s, pool[s].ratio-center) for s in members)
    m20 = {s: r.m20 for s, r in pool.items()}
    market = median(m20.values())
    peers, expected = peer_medians(sectors, m20), peer_medians(sectors, adjusted)
    readings = {
        s: Evidence(
            r.industry, r.m20, r.ratio, adjusted.get(s),
            adjusted[s]-expected[s] if s in expected else None, peers[s], market,
        ) for s, r in pool.items()
    }
    ordered = sorted(pool, key=lambda s: (volatility[s]-amounts[s], s))
    queue = tuple(
        Pick(s, pool[s].industry, None, "short") for s in ordered[:LIMIT] if m20[s] > 0
    )
    return readings, queue


def observations(con, first, last):
    # lag(liquidity_20,5) ends at t-5. A complete 61-close segment is required by P.
    cursor = con.execute("""
        WITH status AS (
            SELECT symbol,trade_date,
                bool_and(coalesce(status='normal' AND length(trim(source_name))>0
                         AND batch_id IS NOT NULL, false)) AS normal
            FROM market.security_status_event WHERE trade_date BETWEEN ? AND ?
            GROUP BY symbol,trade_date
        ), amounts AS (
            SELECT p.trade_date,p.symbol,p.liquidity_20,p.volatility_20,p.momentum_60,
                   p.momentum_20,p.reversal_5,p.abnormal_volume_pressure,
                   lag(p.liquidity_20,5) OVER w AS previous,
                   sum(b.amount) OVER (w ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS recent,
                   b.special_treatment_status
            FROM panel p JOIN market.daily_bar b USING(symbol,trade_date)
            WINDOW w AS (PARTITION BY p.symbol ORDER BY p.seq)
        )
        SELECT a.* EXCLUDE(special_treatment_status),
               coalesce(s.normal,false) AND
                 lower(trim(coalesce(a.special_treatment_status,''))) IN ('normal','none','')
        FROM amounts a LEFT JOIN status s USING(symbol,trade_date)
        WHERE a.trade_date BETWEEN ? AND ? ORDER BY a.trade_date,a.symbol
    """, [first, last, first, last])
    rows = (r for block in iter(lambda: cursor.fetchmany(4096), []) for r in block)
    yield from groupby(rows, key=lambda r: r[0])


def section(day, rows, labels, history, universe):
    tracked = set().union(*history)
    eligible, measures, trends = [], {}, {}
    for row in rows:
        _, s, amount, vol, _, trend, _, _, previous, recent, normal = row
        if trend is not None and s in tracked:
            trends[s] = trend
        if not normal or amount is None or vol is None or not universe.admits(s, day):
            continue
        eligible.append(prior.Signal(*row[1:8]))
        measures[s] = previous, recent
    members, _, census = prior.cohorts(eligible)
    inputs = []
    for r in eligible:
        s = r.symbol
        if s not in members:
            continue
        previous, recent = measures[s]
        if not previous or not recent:
            raise ValueError("missing 5/20 amount after 61-observation guard")
        inputs.append(Reading(
            s, labels.get(s, industries.UNKNOWN), r.liquidity, r.vol, -r.reversal, r.m20,
            (recent/(5*previous)).quantize(D("0.0000000001")),
        ))
    readings, queue = scores(inputs)
    selected = {p.symbol for p in queue}
    history.append(selected)
    evidence = {s: readings[s] for s in sorted(tracked | selected) if s in readings}
    trends.update({s: readings[s].m20 for s in selected})
    close = Close(day, queue, evidence, trends)
    census.update(
        peers=len(readings), missing_l=sum(v.shock is None for v in readings.values()),
        head=len(queue), sectors=len({v.industry for v in readings.values()}),
    )
    return close, census, digest(inputs)


def build(data, progress=print):
    with screen.connect(data) as con:
        days = screen.calendar(con)
        con.execute("""
            CREATE VIEW control.market.security_industry_history
            AS FROM lake.market.security_industry_history
        """)
        starts, stops, sectors = industries._industries(con, days[screen.HISTORY:])
        universe = screen.scope.catalog(con)
    sample = days[screen.HISTORY:]
    tape, labels, hashes = {}, {}, []
    history = deque(maxlen=TRACK)
    common, counts = Counter(), Counter()
    for lo in range(0, len(sample), screen.BLOCK):
        block = sample[lo:lo+screen.BLOCK]
        with screen.connect(data) as con:
            screen.replay.set_market_dates(con, days[lo], block[-1])
            screen.pv.build_history(con, break_ambiguous_actions=True, ordered_market=True)
            stream = observations(con, block[0], block[-1])
            for d, (day, rows) in zip(block, stream, strict=True):
                if day != d:
                    raise ValueError("factor calendar changed")
                i = len(tape)
                for s in stops[i]:
                    labels.pop(s)
                for s, value in starts[i]:
                    if s in labels:
                        raise ValueError("ambiguous industry assignment")
                    labels[s] = value
                close, census, signature = section(day, rows, labels, history, universe)
                if i < len(sample)-screen.TAIL:
                    common.update(census)
                counts.update(census)
                tape[d] = close
                hashes.append((d, signature, digest(close)))
        progress("signals", block[-1], len(tape), flush=True)
    if ([common[k] for k in ("eligible", "liquid", "complete")] != [4193835, 3355635, 3304550]
            or list(tape) != sample):
        raise ValueError("different historical short-term universe")
    return tape, dict(
        version=VERSION, pv=screen.pv.VERSION, calendar=digest(sample), universe=universe.sha256,
        industry=sectors, signals=digest(hashes), census=counts, comparable=common,
    )
