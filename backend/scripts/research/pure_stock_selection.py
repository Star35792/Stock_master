"""Frozen main-board shortlists. Only close-time fields, no holdings or future returns."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal as D, Inexact, localcontext
from fractions import Fraction
from types import MappingProxyType
from typing import NamedTuple

from scripts.research import (
    main_board_price_queues as stock,
    mixed_policy_panel as reference,
)
from scripts.research.mixed_candidate_queue import Pick

VERSION = "pure_stock_selection_v1"
WATCH_VERSION = "pure_stock_cash_watch_v2"
ARMS = ("income", "floor", "cut", "volume", "value", "fragile")
digest = stock.digest


class Watch(NamedTuple):
    """Only members of the common pool have ranks, twice the zero-based mean rank."""

    yield_score: Fraction | None
    liquidity: D | None
    volatility: D | None
    liq_rank: int | None
    vol_rank: int | None
    yield_rank: int | None
    industry: str
    peers_up: int | None
    peers: int | None
    annual_cash: tuple[D, D, D] | None
    conservative: Fraction | None
    peer_yield: Fraction | None


@dataclass(frozen=True, slots=True)
class Close(Mapping):
    """Only the small post-filter lists and coverage evidence survive each close."""

    queues: Mapping[str, tuple[Pick, ...]]
    trends: Mapping[str, tuple[D | None, D | None]]
    watch: Mapping[str, Watch | None]
    eligible: int
    dividends: int
    stability: int
    inputs_sha256: str

    def __getitem__(self, key):
        return self.queues[key]

    def __iter__(self):
        return iter(self.queues)

    def __len__(self):
        return len(self.queues)


def _terms(pool, inputs):
    income, floor, cut, stability, conservative = {}, {}, {}, {}, {}
    with localcontext(prec=40) as ctx:
        ctx.traps[Inexact] = True
        for s, v in pool.items():
            close, annual, stable = inputs[s]
            if not isinstance(close, D) or not close.is_finite() or close <= 0:
                raise ValueError("invalid unadjusted close")
            if stable is not None:
                if not isinstance(stable, D) or not stable.is_finite() or stable > 0:
                    raise ValueError("expected negative volume coefficient of variation")
                stability[s] = stable
            if annual is None and v.cash_3y is None:
                continue
            if (
                not isinstance(annual, tuple) or len(annual) != 3
                or any(not isinstance(x, D) or not x.is_finite() or x <= 0 for x in annual)
                or sum(annual) != v.cash_3y or v.yield_score * (3 * Fraction(close)) != v.cash_3y
            ):
                raise ValueError("three completed cash years disagree with historical yield")
            # Original per-share amounts, before personal withholding, at the raw close.
            price = Fraction(close)
            income[s] = v.yield_score
            lo, mid, _ = sorted(annual)
            latest = Fraction(annual[-1]) / price
            floor[s] = Fraction(lo) / price
            cut[s] = min(latest, v.yield_score)
            conservative[s] = latest if annual[-1] <= mid else Fraction(mid) / price
    return income, floor, cut, stability, conservative


def _peer_yields(pool, conservative):
    """Sort once per industry. Exclude self only when it belongs to the common pool."""
    groups = defaultdict(list)
    for s, value in conservative.items():
        label = pool[s].industry
        if label != stock.UNKNOWN:
            groups[label].append((value, s))
    peers, centers = {}, {}
    for label, rows in groups.items():
        if len(rows) < 5:
            continue
        rows.sort()
        low, high = rows[(len(rows)-1)//2][0], rows[len(rows)//2][0]
        centers[label] = low if low == high else (low + high) / 2
        if len(rows) < 6:
            continue
        left, right = (len(rows)-2)//2, (len(rows)-1)//2
        for i, (_, s) in enumerate(rows):
            low = rows[left + (i <= left)][0]
            high = rows[right + (i <= right)][0]
            peers[s] = low if low == high else (low + high) / 2
    return peers, centers


def _scores(pool, terms, inputs, peers):
    low = stock.twice_ranks({s: v.volatility for s, v in pool.items()})
    amount = stock.twice_ranks({s: v.liquidity.copy_negate() for s, v in pool.items()})
    last = 2 * (len(pool)-1)
    income, floor, cut = (
        stock.twice_ranks({s: -x for s, x in values.items()}) for values in terms[:3]
    )
    stable = stock.twice_ranks({s: x.copy_negate() for s, x in terms[3].items()})
    scores = {
        name: {s: low[s] + amount[s] + ranks.get(s, last) for s in pool}
        for name, ranks in (("income", income), ("floor", floor), ("cut", cut))
    }
    scores["volume"] = {
        s: 2 * (low[s] + income.get(s, last)) + amount[s] + stable.get(s, last)
        for s in pool
    }
    # Rank spreads before eligibility screens. Weak dividends may lose their place
    # but still count toward the peer reference and the cross-sectional ranks.
    conservative = terms[4]
    spread = stock.twice_ranks({s: peer - conservative[s] for s, peer in peers.items()})
    scores["value"] = {
        s: low[s] + amount[s] + spread[s] for s, peer in peers.items()
        if conservative[s] > peer
        and inputs[s].annual_cash[-1] >= min(inputs[s].annual_cash[:2])
    }
    return scores, (amount, low, income)


def _outside(item, centers):
    """A cash observation cannot restore an entry rank or a missing quote."""
    if item is None:
        return None
    price, cash, label = item
    if (
        not isinstance(price, D) or not price.is_finite() or price <= 0
        or not isinstance(cash, tuple) or len(cash) != 3
        or any(not isinstance(x, D) or not x.is_finite() or x <= 0 for x in cash)
    ):
        return None
    label = (label or "").strip() or stock.UNKNOWN
    score = sum(map(Fraction, cash)) / (3 * Fraction(price))
    conservative = Fraction(min(cash[-1], sorted(cash)[1])) / Fraction(price)
    return Watch(
        score, None, None, None, None, None, label, None, None, cash,
        conservative, centers.get(label),
    )


def _watch(pool, inputs, ranks, tracked, conservative, peer_yields, centers, holding_inputs):
    """Use common-pool peers only and exclude the stock itself, even if already held."""
    amount, low, income = ranks
    all_names = Counter(v.industry for v in pool.values())
    up = Counter(v.industry for v in pool.values() if v.momentum_60 > 0)
    watch = {}
    for s in tracked:
        row = pool.get(s)
        if row is None:
            watch[s] = _outside(holding_inputs.get(s), centers)
            continue
        peers = peers_up = None
        if row.industry != stock.UNKNOWN and all_names[row.industry] > 1:
            peers = all_names[row.industry] - 1
            peers_up = up[row.industry] - int(row.momentum_60 > 0)
        watch[s] = Watch(
            row.yield_score, row.liquidity, row.volatility, amount[s], low[s], income.get(s),
            row.industry, peers_up, peers, inputs[s].annual_cash,
            conservative.get(s), peer_yields.get(s),
        )
    return MappingProxyType(watch)


def day(stocks, inputs, *, verify=False, previous=(), observations=None, holding_inputs=None):
    """The four trend screens gate after the cut. Value requires no positive momentum."""
    pool, _ = stock._pool(stocks)
    if set(inputs) != {v.symbol for v in stocks}:
        raise ValueError("missing or extra selection observations")
    terms = _terms(pool, inputs)
    queues = {}
    peers, centers = _peer_yields(pool, terms[4])
    groups, ranks = _scores(pool, terms, inputs, peers)
    for name, scores in groups.items():
        head = sorted(scores, key=lambda s: (scores[s], s))[:stock.LIMIT]
        queues[name] = tuple(
            Pick(s, pool[s].industry, pool[s].z, name)
            for s in head if name == "value" or pool[s].momentum_60 > 0
        )
    if verify and queues["income"] != stock.day(stocks, verify=True)[0]["income"]:
        raise ValueError("pure-stock baseline diverged from the original income ranking")
    queues["fragile"] = tuple(
        p for p in queues["income"]
        if pool[p.symbol].momentum_60 <= max(0, pool[p.symbol].max_gain)
    )
    if observations is None:
        observations = {v.symbol: (v.momentum_20, v.momentum_60) for v in stocks}
    admitted = queues["income"] + queues["value"]
    tracked = set(previous)
    if holding_inputs is None:
        # Standalone callers may have only the pre-liquidity stock rows. Never
        # infer a quote for a security absent from the supplied observations.
        holding_inputs = {
            s: stock.panel.HoldingInputs(inputs[s].close, inputs[s].annual_cash, v.industry)
            for v in stocks if (s := v.symbol) in tracked and s not in pool and s in observations
        }
    elif not holding_inputs.keys() <= tracked:
        raise ValueError("unexpected symbol outside the prior watch list")
    tracked.update(p.symbol for p in admitted)
    trends = {s: observations.get(s, (None, None)) for s in sorted(tracked)}
    if any(trends[p.symbol] != (pool[p.symbol].momentum_20, pool[p.symbol].momentum_60)
           for p in admitted):
        raise ValueError("daily trends disagree with the buy shortlist")
    return Close(
        MappingProxyType(queues), MappingProxyType(trends),
        _watch(pool, inputs, ranks, trends, terms[4], peers, centers, holding_inputs),
        len(pool), len(terms[0]), len(terms[3]),
        digest([(s, inputs[s]) for s in pool]),
    )


def evidence(days, closes):
    """Bind all lists, including order, to the same dates and within-day stock identities."""
    if list(closes) != list(days) or list(days) != sorted(set(days)):
        raise ValueError("missing, duplicate or reordered stock close")
    projections = {k: [] for k in ARMS}
    counts = dict.fromkeys(ARMS, 0)
    changes = {
        k: dict(changed_days=0, membership_changed_days=0, common_picks=0)
        for k in ARMS[1:-1]
    }
    inputs, trend_hashes, watch_hashes, tracked = [], [], [], set()
    trend_days = observed_20 = observed_60 = watch_days = 0
    outside_days = outside_peers = outside_cuts = 0
    for stamp, close in closes.items():
        if (
            not isinstance(close, Close) or tuple(close) != ARMS
            or not 0 <= close.stability <= close.eligible
            or not 0 <= close.dividends <= close.eligible
        ):
            raise ValueError("incomplete pure-stock close")
        inputs.append((
            stamp, close.eligible, close.dividends, close.stability, close.inputs_sha256,
        ))
        identities = {}
        base = tuple(p.symbol for p in close["income"])
        for key, queue in close.items():
            source = "income" if key == "fragile" else key
            if (
                not isinstance(queue, tuple) or len(queue) > min(stock.LIMIT, close.eligible)
                or any(not isinstance(p, Pick) or p.source != source or p.score is not None
                       or not stock.panel.scope.ordinary(p.symbol)
                       or identities.setdefault(p.symbol, (p.industry, p.z)) != (p.industry, p.z)
                       for p in queue)
                or len({p.symbol for p in queue}) != len(queue)
            ):
                raise ValueError("invalid pure-stock shortlist")
            counts[key] += len(queue)
            projections[key].append((stamp, digest(stock._projection(queue))))
            if key in changes:
                picks = tuple(p.symbol for p in queue)
                changes[key]["changed_days"] += picks != base
                changes[key]["membership_changed_days"] += set(picks) != set(base)
                changes[key]["common_picks"] += len(set(picks).intersection(base))
        fragile = close["fragile"]
        if fragile != tuple(p for p in close["income"] if p in fragile):
            raise ValueError("fragile names must be a subsequence of income")
        admitted = set(base).union(p.symbol for p in close["value"])
        tracked.update(admitted)
        if close.trends.keys() != tracked or any(
            not isinstance(pair, tuple) or len(pair) != 2
            or any(x is not None and (not isinstance(x, D) or not x.is_finite()) for x in pair)
            for pair in close.trends.values()
        ):
            raise ValueError("invalid trend values or noncausal tracking universe")
        if (
            close.watch.keys() != tracked or any(close.watch[s] is None for s in admitted)
            or any(w is not None and not isinstance(w, Watch) for w in close.watch.values())
        ):
            raise ValueError("missing or unexpected factor watch")
        trend_hashes.append((stamp, digest(dict(close.trends))))
        watch_hashes.append((stamp, digest(dict(close.watch))))
        for s, w in close.watch.items():
            if w is None:
                continue
            watch_days += 1
            if w.liq_rank is not None:
                continue
            if (
                s in admitted or w.annual_cash is None or w.conservative is None
                or any(x is not None for x in (w.liquidity, w.volatility, w.vol_rank, w.yield_rank))
                or w.industry == stock.UNKNOWN and w.peer_yield is not None
            ):
                raise ValueError("invalid cash-only observation outside the common pool")
            outside_days += 1
            outside_peers += w.peer_yield is not None
            outside_cuts += w.annual_cash[-1] < min(w.annual_cash[:2])
        trend_days += len(close.trends)
        observed_20 += sum(x is not None for x, _ in close.trends.values())
        observed_60 += sum(x is not None for _, x in close.trends.values())
    return dict(
        version=VERSION, source=reference.SOURCE, calendar=digest(days), sessions=len(days),
        eligible=sum(c.eligible for c in closes.values()),
        dividends=sum(c.dividends for c in closes.values()),
        stability=sum(c.stability for c in closes.values()),
        inputs_sha256=digest(inputs), counts=counts, vs_income=changes,
        trends_sha256=digest(trend_hashes), trend_symbols=len(tracked), trend_days=trend_days,
        observed_20=observed_20, observed_60=observed_60,
        watch_sha256=digest(watch_hashes), watch_days=watch_days,
        watch_version=WATCH_VERSION, outside_watch_days=outside_days,
        outside_peer_days=outside_peers, outside_cut_days=outside_cuts,
        missing_watch_days=trend_days-watch_days,
        shortlists={k: digest(v) for k, v in projections.items()},
    )


def build(h, *, progress=None):
    """Return nothing until both the historical panel and baseline queue digests match."""
    days = h.days[-stock.panel.venue.SAMPLE:]
    closes, tracked = {}, set()

    def observe(stamp, stocks, inputs, observations, holding_inputs):
        i = len(closes)
        if i >= len(days) or days[i] != stamp or stamp in closes:
            raise ValueError("misaligned pure-stock observations")
        closes[stamp] = day(
            stocks, inputs, previous=tracked, observations=observations,
            holding_inputs=holding_inputs,
            verify=i % 60 == 0 or i == len(days)-1,
        )
        tracked.update(closes[stamp].trends)

    source = stock.panel.stream(
        h, observe, progress=progress, selection_inputs=True, tracked=tracked,
    )
    proof = evidence(days, closes)
    original = reference.prior.third_control()["rules"]["panel"]
    baseline = original["arms"]["income"]
    if (
        digest(source) != reference.SOURCE or digest(original) != reference.prior.PANEL
        or digest(original["panel"]) != reference.SOURCE
        or source["calendar_sha256"] != proof["calendar"]
        or proof["shortlists"]["income"] != baseline["after_sha256"]
        or proof["counts"]["income"] != baseline["after"]
        or proof["eligible"] != original["totals"]["eligible"]
        or proof["dividends"] != original["totals"]["income"]
    ):
        raise ValueError("historical eligibility, market or pure-stock control changed")
    return MappingProxyType(closes), proof
