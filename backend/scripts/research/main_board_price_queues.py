"""Seven matched stock queues from one verified main-board close. No ETF or execution."""

from collections import Counter, defaultdict
from decimal import Decimal as D, Inexact, localcontext
from fractions import Fraction
from statistics import median

from scripts.research import main_board_price_panel as panel
from scripts.research.mixed_candidate_queue import Pick

VERSION = "main_board_price_queues_v1"
ARMS = ("base", "lag", "rev", "rev_now", "tail", "income", "relative")
BANDS = ("base", "rev", "tail", "income", "relative")
BAND = dict(zip(ARMS, ("base", "base", "rev", "rev", "tail", "income", "relative"), strict=True))
NOW = frozenset({"base", "rev_now", "income"})
LIMIT = 16
UNKNOWN = panel.original.UNKNOWN
digest = panel.digest
twice_ranks = panel.ranks.old.twice_ranks


def _pool(stocks):
    """Preserve the old cross-sectional ordinal through all subsequent exclusions."""
    pool, seen = {}, set()
    liquid = 0
    for i, row in enumerate(stocks, 1):
        if (
            not isinstance(row, panel.Stock) or type(row.old_rank) is not int or row.old_rank != i
            or not isinstance(row.symbol, str) or row.symbol in seen
            or not panel.scope.ordinary(row.symbol) or type(row.liquid) is not bool
            or not isinstance(row.industry, str) or not row.industry.strip()
            or row.industry.strip() != row.industry
        ):
            raise ValueError("invalid or reordered stock panel")
        seen.add(row.symbol)
        if not row.liquid:
            continue
        liquid += 1
        inputs = row.volatility, row.momentum_20, row.momentum_60, row.lagged_60, row.max_gain
        if any(x is not None and (not isinstance(x, D) or not x.is_finite()) for x in inputs):
            raise ValueError("non-decimal or non-finite factor")
        if None in inputs or not row.volatility:
            continue
        if (
            row.volatility < 0 or not isinstance(row.liquidity, D)
            or not row.liquidity.is_finite() or row.liquidity <= 0
            or not isinstance(row.z, D) or not row.z.is_finite()
            or (row.yield_score is None) != (row.cash_3y is None)
            or row.yield_score is not None and (
                not isinstance(row.yield_score, Fraction) or row.yield_score <= 0
                or not isinstance(row.cash_3y, D) or not row.cash_3y.is_finite() or row.cash_3y <= 0
            )
        ):
            raise ValueError("invalid eligible stock factors")
        pool[row.symbol] = row
    return pool, liquid


def _residuals(pool):
    members = defaultdict(list)
    for v in pool.values():
        if v.industry != UNKNOWN:
            members[v.industry].append(v.momentum_20)
    # Source fields are DECIMAL(24,10). A median may add a decimal place.
    with localcontext() as ctx:
        ctx.prec = 40
        ctx.traps[Inexact] = True
        centers = {k: median(xs) for k, xs in members.items() if len(xs) >= 2}
        return {
            s: v.momentum_20-centers[v.industry] if v.industry in centers else D()
            for s, v in pool.items()
        }, sum(len(xs) == 1 for xs in members.values())


def _scores(pool):
    """All terms are twice the zero-based mean rank. Missing income gets the last place."""
    missing = 2*(len(pool)-1)
    low = twice_ranks({s: v.volatility for s, v in pool.items()})
    high = twice_ranks({s: v.liquidity for s, v in pool.items()})
    common = {s: low[s]+missing-high[s] for s in pool}
    residuals, singleton = _residuals(pool)
    third = dict(
        rev=twice_ranks({s: v.momentum_20 for s, v in pool.items()}),
        tail=twice_ranks({s: v.max_gain for s, v in pool.items()}),
        income=twice_ranks({
            s: -v.yield_score for s, v in pool.items() if v.yield_score is not None
        }),
        relative=twice_ranks(residuals),
    )
    scores = {"base": {s: v.old_rank for s, v in pool.items()}}
    for name, ranks in third.items():
        scores[name] = {s: common[s]+ranks.get(s, missing) for s in pool}
    return scores, singleton


def _head(scores):
    ordered = sorted(scores, key=lambda s: (scores[s], s))
    chosen = ordered[:LIMIT]
    cutoff = scores[chosen[-1]] if len(chosen) == LIMIT else None
    ties = clipped = 0
    if cutoff is not None:
        ties = sum(value == cutoff for value in scores.values())
        clipped = ties-sum(scores[s] == cutoff for s in chosen)
    return chosen, dict(
        band=len(chosen), cutoff=cutoff, tied=ties, clipped=clipped,
        before_sha256=digest([(s, scores[s]) for s in chosen]),
    )


def _independent(pool, scores, heads):
    """Check complete scores by frequency counts and industry medians as rational values."""
    def ranks(values, *, down=False):
        freq = Counter(values.values())
        places, i = {}, 0
        for value in sorted(freq, reverse=down):
            places[value] = 2*i+freq[value]-1
            i += freq[value]
        return {s: places[value] for s, value in values.items()}

    m20 = {s: Fraction(v.momentum_20) for s, v in pool.items()}
    by_industry = defaultdict(list)
    for s, v in pool.items():
        by_industry[v.industry].append(m20[s])
    for items in by_industry.values():
        items.sort()
    relative = {}
    for s, v in pool.items():
        values = by_industry[v.industry]
        i = len(values)
        baseline = (values[(i-1)//2]+values[i//2])/2
        relative[s] = 0 if v.industry == UNKNOWN else m20[s]-baseline
    vol = ranks({s: v.volatility for s, v in pool.items()})
    amount = ranks({s: v.liquidity for s, v in pool.items()}, down=True)
    terms = dict(
        rev=ranks(m20), tail=ranks({s: v.max_gain for s, v in pool.items()}),
        income=ranks({s: v.yield_score for s, v in pool.items() if v.yield_score}, down=True),
        relative=ranks(relative),
    )
    if heads["base"] != list(pool)[:LIMIT]:
        raise ValueError("different original ordinal")
    for name, term in terms.items():
        check = {s: vol[s]+amount[s]+term.get(s, 2*len(pool)-2) for s in pool}
        chosen = [s for _, s in sorted((score, s) for s, score in check.items())[:LIMIT]]
        if scores[name] != check or heads[name] != chosen:
            raise ValueError(f"independent rank mismatch in {name}")


def _projection(queue):
    return [(v.symbol, v.industry, v.z, v.source) for v in queue]


def day(stocks, *, verify=False):
    """Consume one complete panel.Stock tuple. The trend test follows the top-16 cut."""
    pool, liquid = _pool(stocks)
    scores, singleton = _scores(pool)
    heads, bounds = {}, {}
    for band in BANDS:
        heads[band], bounds[band] = _head(scores[band])
    if verify:
        _independent(pool, scores, heads)
    queues = {}
    for name in ARMS:
        # Pick.z remains the current observation, even for a lagged gate. Never filter by z.
        rows = (pool[s] for s in heads[BAND[name]])
        queues[name] = tuple(
            Pick(v.symbol, v.industry, v.z, name) for v in rows
            if (v.momentum_60 if name in NOW else v.lagged_60) > 0
        )
    counts = dict(
        admitted=len(stocks), liquid=liquid, eligible=len(pool),
        income=sum(v.yield_score is not None for v in pool.values()),
        unknown=sum(v.industry == UNKNOWN for v in pool.values()), singleton=singleton,
    )
    return queues, dict(
        counts=counts, pool_sha256=digest(tuple(pool)), bands=bounds,
        kept={name: len(q) for name, q in queues.items()},
        after_sha256={name: digest(_projection(q)) for name, q in queues.items()},
    )


def build(h, *, progress=None):
    """Build only compact post-gate picks and evidence. Never publish a partial stream."""
    output, notes, checks = {}, [], []
    expected = h.days[-panel.venue.SAMPLE:]

    def observe(d, stocks):
        i = len(notes)
        if i >= len(expected) or expected[i] != d or d in output:
            raise ValueError("missing, repeated or unordered queue day")
        check = i % 60 == 0 or i == len(expected)-1
        queues, proof = day(stocks, verify=check)
        output[d] = queues
        notes.append((d, proof))
        if check:
            checks.append(d)

    source = panel.stream(h, observe, progress=progress)
    if (
        list(output) != expected or len(notes) != panel.venue.SAMPLE
        or source["sessions"] != len(notes) or source["calendar_sha256"] != digest(expected)
        or source["version"] != panel.VERSION
    ):
        raise ValueError("incomplete or different panel")
    totals = Counter()
    for _, proof in notes:
        totals.update(proof["counts"])
    if (
        totals["admitted"] != source["coverage"]["eligible"]
        or totals["liquid"] != source["coverage"]["liquid"]
    ):
        raise ValueError("different panel coverage")

    summaries = {}
    for name in ARMS:
        take = [p["kept"][name] for _, p in notes]
        before = [(d, p["bands"][BAND[name]]) for d, p in notes]
        summaries[name] = dict(
            band=BAND[name], trend="momentum_60" if name in NOW else "lagged_60",
            before=sum(x["band"] for _, x in before), after=sum(take), empty=take.count(0),
            max_kept=max(take), max_tied=max(x["tied"] for _, x in before),
            clipped_days=sum(x["clipped"] > 0 for _, x in before),
            max_clipped=max(x["clipped"] for _, x in before),
            before_sha256=digest([(d, x["before_sha256"]) for d, x in before]),
            after_sha256=digest([(d, p["after_sha256"][name]) for d, p in notes]),
        )
    coverage = tuple(notes[0][1]["counts"])
    daily = [
        (d, tuple(p["counts"][k] for k in coverage), tuple(p["kept"][k] for k in ARMS),
         tuple(tuple(p["bands"][k][x] for x in ("cutoff", "tied", "clipped")) for k in BANDS))
        for d, p in notes
    ]
    return output, dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        panel=source, sessions=len(notes), verified_days=checks, totals=totals, arms=summaries,
        pool_sha256=digest([(d, p["pool_sha256"]) for d, p in notes]),
        notes_sha256=digest(notes), daily_counts=coverage, daily_arms=ARMS, daily_bands=BANDS,
        daily=daily, daily_sha256=digest(daily),
    )
