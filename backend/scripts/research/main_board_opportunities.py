"""Daily main-board research candidates. No orders, valuation or database opening here."""

from bisect import bisect_left
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal as D
from fractions import Fraction
from itertools import groupby
from statistics import median

from scripts.research import (
    challenge_main_board_execution as execution,
    freeze_main_board as ranks,
    replay_dynamic_stock_pool as replay,
)

VERSION = "main_board_opportunities_v1"
ARMS = ("old", "low", "stable", "yield", "strength", "sector")
LIMIT = 24
UNKNOWN = "unknown"
_SCALE = D(60).sqrt()
_UNIT = D("0.00000001")


@dataclass(frozen=True, slots=True)
class Candidate:
    symbol: str
    industry: str
    momentum: D | None
    volatility: D
    z: D | None
    max_gain: D | None


def _score(momentum, volatility):
    # pv16-asof-v1 volatility_20 is the population SD of 19 daily simple returns.
    if momentum is None or not volatility:
        return None
    return (momentum / (volatility * _SCALE)).quantize(_UNIT, rounding=ROUND_HALF_UP)


def _industries(con, days):
    """Sparse boundary changes for half-open intervals. No current-label fallback."""
    rows = con.execute("""
        SELECT symbol,effective_from,effective_to,industry,source_name
        FROM control.market.security_industry_history
        WHERE effective_from<=? AND (effective_to IS NULL OR effective_to>?)
        ORDER BY ALL
    """, [days[-1], days[0]]).fetchall()
    starts, stops = defaultdict(list), defaultdict(list)
    for s, start, end, raw, source in rows:
        if end is not None and end <= start:
            raise ValueError("invalid industry interval")
        i = bisect_left(days, start)
        j = len(days) if end is None else bisect_left(days, end)
        if i >= j:
            continue
        label = (raw or "").strip()
        if not label or label.casefold() == UNKNOWN or not (source or "").strip():
            label = UNKNOWN
        starts[i].append((s, label))
        stops[j].append(s)
    return starts, stops, replay.digest(rows)


def _dividends(con, days, universe):
    """Only sparse actions are read across years. A duplicate ex-date breaks coverage."""
    first = date(days[0].year - 3, 1, 1)
    cursor = con.execute("""
        SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio,
               rights_issue_ratio,rights_issue_price,split_ratio,source_name,id,record_date
        FROM market.corporate_action WHERE ex_date BETWEEN ? AND ?
        ORDER BY ex_date,symbol,id
    """, [first, days[-1]])
    keys = [c[0] for c in cursor.description]
    pending = deque()
    rows = cursor.fetchall()
    for (d, s), section in groupby(rows, key=lambda row: (row[1], row[0])):
        listing = universe.master.get(s)
        if listing is None:
            continue
        group = [dict(zip(keys, row, strict=True)) for row in section]
        amount = execution.pure_cash(group)
        record = group[0]["record_date"]
        if not listing.valid(d) or (record and (record >= d or not listing.valid(record))):
            amount = None
        pending.append((d, s, amount))
    return pending, replay.digest((first, days[-1], rows))


class _Income:
    """Use three closed calendar years. Other terms also disqualify from their ex-date."""

    def __init__(self, pending):
        self.pending = pending
        self.annual = defaultdict(Counter)
        self.invalid = defaultdict(set)
        self.year = None
        self.cash = {}

    def _advance(self, before):
        while self.pending and self.pending[0][0] < before:
            self._post()

    def _post(self):
        d, s, amount = self.pending.popleft()
        if amount is None:
            self.invalid[d.year].add(s)
            self.cash.pop(s, None)
        else:
            self.annual[d.year][s] += amount

    def as_of(self, day):
        if self.year != day.year:
            self.year = day.year
            self._advance(date(self.year, 1, 1))
            years = range(self.year - 3, self.year)
            eligible = set.intersection(*(set(self.annual[y]) - self.invalid[y] for y in years))
            self.cash = {s: sum(self.annual[y][s] for y in years) for s in eligible}
        while self.pending and self.pending[0][0] <= day:
            self._post()
        return self.cash


def _sections(con, days):
    # Mirror freeze_main_board.bands' input columns and status reduction. The rank_day
    # observer below remains the sole eligibility filter. Apply the date cut AFTER MAX20.
    cursor = con.execute("""
        WITH status AS (
            SELECT symbol, trade_date,
                bool_and(coalesce(status='normal' AND length(trim(source_name))>0
                                  AND batch_id IS NOT NULL, false)) AS normal
            FROM control.market.security_status_event
            WHERE trade_date BETWEEN ? AND ? GROUP BY symbol,trade_date
        ), observations AS (
            SELECT symbol,trade_date,liquidity_20,volatility_20,momentum_60,
                CASE WHEN count(ret_1d) OVER w=20 AND min(seq) OVER w=seq-19
                     THEN max(ret_1d) OVER w END AS max_gain
            FROM panel WHERE trade_date<=?
            WINDOW w AS (PARTITION BY symbol ORDER BY seq ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)
        )
        SELECT p.trade_date,p.symbol,p.liquidity_20,p.volatility_20,p.momentum_60,
               s.normal,b.special_treatment_status,p.max_gain,b.close
        FROM observations p LEFT JOIN status s USING (symbol,trade_date)
        JOIN market.daily_bar b USING (symbol,trade_date)
        WHERE p.trade_date BETWEEN ? AND ? AND b.adjust_type='none'
        ORDER BY p.trade_date,p.symbol
    """, [days[0], days[-1], days[-1], days[0], days[-1]])
    stream = (row for chunk in iter(lambda: cursor.fetchmany(8192), []) for row in chunk)
    for day, rows in groupby(stream, key=lambda r: r[0]):
        yield day, [r[1:] for r in rows]


def _rotate(members, strength, coverage):
    """The median uses all observed momenta, including negative and zero values."""
    values = defaultdict(list)
    for row in members:
        if row.industry != UNKNOWN and row.momentum is not None:
            values[row.industry].append(row.momentum)
    scores = {s: median(v) for s, v in values.items() if len(v) >= 5}
    seats = defaultdict(deque)
    for item in strength:
        if item.z > 0 and scores.get(item.industry, 0) > 0:
            seats[item.industry].append(item)
    coverage.update(
        industries=len(values), industries_five=len(scores), industries_ranked=len(seats),
        sector_qualified=sum(map(len, seats.values())),
    )
    # A sector tie uses its strongest candidate's code, independent of industry names.
    order = sorted(seats, key=lambda s: (-scores[s], seats[s][0].symbol))
    chosen = []
    while order and len(chosen) < LIMIT:
        for label in order:
            chosen.append(seats[label].popleft())
            if len(chosen) == LIMIT:
                break
        order = [label for label in order if seats[label]]
    return tuple(chosen)


def _rank(eligible, band, extras, industries, cash, coverage):
    ordered = sorted(eligible, key=lambda s: (-eligible[s][0], s))
    pool = ordered[:(4 * len(ordered) + 4) // 5]
    candidates = {}
    for symbol in set(pool).union(band):
        _, vol, momentum = eligible[symbol]
        gain, close = extras[symbol]
        if (
            not isinstance(close, D) or not close.is_finite() or close <= 0
            or (gain is not None and (not isinstance(gain, D) or not gain.is_finite()))
        ):
            raise ValueError("missing close or invalid daily maximum")
        candidates[symbol] = Candidate(
            symbol, industries.get(symbol, UNKNOWN), momentum, vol, _score(momentum, vol), gain,
        )
    liquid = [candidates[s] for s in pool]
    low = sorted(liquid, key=lambda x: (x.volatility, x.symbol))
    complete = sorted(
        (x for x in liquid if x.max_gain is not None), key=lambda x: (-x.max_gain, x.symbol),
    )
    stable = {x.symbol for x in complete[(len(complete) + 9) // 10:]}
    yields = sorted(
        (s for s in pool if s in cash),
        key=lambda s: (-Fraction(cash[s]) / (3 * Fraction(extras[s][1])), s),
    )
    top = set(yields[:(len(yields) + 4) // 5])
    strength = sorted(
        (x for x in liquid if x.z is not None and x.momentum > 0),
        key=lambda x: (-x.z, x.symbol),
    )
    coverage.update(
        liquid=len(pool), max20=len(complete), stable_qualified=len(stable),
        three_year_cash=len(yields), yield_top=len(top), strength_qualified=len(strength),
        momentum=sum(x.momentum is not None for x in liquid),
        positive=sum(x.momentum is not None and x.momentum > 0 for x in liquid),
        zero_volatility=sum(not x.volatility for x in liquid),
        unknown_industry=sum(x.industry == UNKNOWN for x in liquid),
    )
    return {
        "old": tuple(candidates[s] for s in band),
        "low": tuple(low[:LIMIT]),
        "stable": tuple(x for x in low if x.symbol in stable)[:LIMIT],
        "yield": tuple(x for x in low if x.symbol in top)[:LIMIT],
        "strength": tuple(strength[:LIMIT]),
        "sector": _rotate(liquid, strength, coverage),
    }


def opportunities(con, days, universe, previous_tape):
    """Read the existing untrimmed pv16-asof panel, returning only bounded daily lists."""
    days = list(days)
    if (
        not days or days != sorted(set(days)) or not all(type(d) is date for d in days)
        or [d for d, _ in previous_tape] != days
    ):
        raise ValueError("misaligned reference calendar")
    starts, stops, industries_hash = _industries(con, days)
    events, actions_hash = _dividends(con, days, universe)
    income = _Income(events)
    industries, result = {}, {}
    coverage, removed = Counter(), Counter()
    reports = {k: Counter() for k in ARMS}
    evidence, observations, outputs = [], [], []
    for i, ((d, rows), (expected, tape)) in enumerate(zip(
        _sections(con, days), previous_tape, strict=True,
    )):
        if d != expected:
            raise ValueError("changed observation calendar")
        for s in stops[i]:
            industries.pop(s)
        for s, label in starts[i]:
            if s in industries:
                raise ValueError("overlapping industry histories")
            industries[s] = label

        ranks.select(tape, ())
        sections = []
        ranked, count, dropped, fingerprint = ranks.rank_day(
            d, universe, (r[:6] for r in rows),
            observe=lambda day, values, low, names, out=sections: out.append(values),
        )
        if ranked != [tuple(entry) for entry in tape]:
            raise ValueError("changed old rank band or momentum sign")
        evidence.append((d, count, fingerprint, dropped))
        observations.append((d, replay.digest(rows)))
        removed.update(dropped)
        coverage.update(eligible=count, observations=len(rows))
        group = result[d] = _rank(
            sections[0], [s for s, _ in ranked], {r[0]: r[6:] for r in rows},
            industries, income.as_of(d), coverage,
        )
        for arm, selected in group.items():
            reports[arm].update(
                candidates=len(selected), empty=int(not selected),
                full=int(len(selected) == (ranks.BAND if arm == "old" else LIMIT)),
                positive=sum(c.momentum is not None and c.momentum > 0 for c in selected),
                unknown_momentum=sum(c.momentum is None for c in selected),
                unknown_z=sum(c.z is None for c in selected),
                unknown_industry=sum(c.industry == UNKNOWN for c in selected),
            )
        outputs.append((d, replay.digest({
            k: [(c.symbol, c.industry, c.momentum, c.volatility, c.z, c.max_gain) for c in v]
            for k, v in group.items()
        })))
    sources = dict(
        calendar=replay.digest(days), catalog=universe.sha256,
        previous=replay.digest(previous_tape),
        actions=actions_hash, industries=industries_hash, sections=replay.digest(observations),
    )
    return result, dict(
        version=VERSION, factor_version=ranks.ref.VERSION, sessions=len(days),
        start=days[0], end=days[-1], sources=sources, source_sha256=replay.digest(sources),
        eligible_sha256=replay.digest(evidence), candidates_sha256=replay.digest(outputs),
        rated=coverage["eligible"], removed=removed, coverage=coverage, groups=reports,
    )
