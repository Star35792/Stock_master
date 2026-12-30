"""Two alternative 60-session gates on H's original, pre-trend top sixteen."""

import re
from collections import Counter
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import NamedTuple

from scripts.research import (
    lake_market,
    main_board_price_queues as stocks,
    mixed_policy_panel as reference,
)
from scripts.research.mixed_candidate_queue import Pick

NAME, CONTROL = "income_beta", "income_market"
ARMS = (NAME, CONTROL)
VERSION, SNAPSHOT = "income_beta_v1", 131
SCALE = 10**10  # pv16-asof-v1 DECIMAL(24,10)
PAIRS = {"RB-H": (NAME, "H"), "RM-H": (CONTROL, "H"), "RB-RM": ARMS}
digest = stocks.digest


class Observation(NamedTuple):
    score: int
    momentum: int
    beta: int | None
    peers: int | None


class BetaDay(NamedTuple):
    day: date
    queues: Mapping[str, tuple[Pick, ...]]
    head: tuple[Pick, ...]
    original: tuple[Pick, ...]
    observations: tuple[Observation, ...]
    eligible: int
    total: int
    dividends: int
    pool_sha256: str
    inputs_sha256: str
    returns_sha256: str


def _units(value):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected a finite decimal factor")
    n, d = value.as_integer_ratio()
    result, remainder = divmod(n * SCALE, d)
    if remainder or abs(result) >= 10**24:
        raise ValueError("factor outside DECIMAL(24,10)")
    return result


def _gates(head, observations, size, total):
    """Exclude self from the whole pool mean. Never round the threshold or backfill."""
    original, beta, market = [], [], []
    for p, obs in zip(head, observations, strict=True):
        r, b = obs.momentum, obs.beta
        if r > 0:
            original.append(p)
        if size < 2 or b is None:
            rb = rm = r > 0
        else:
            others = total - r
            rb = r * (size - 1) * SCALE > b * others
            rm = r * (size - 1) > others
        if rb:
            beta.append(p)
        if rm:
            market.append(p)
    return tuple(original), MappingProxyType({NAME: tuple(beta), CONTROL: tuple(market)})


def decide(day, candidates, inputs, factors):
    pool, _ = stocks._pool(candidates)
    if inputs.keys() != factors.keys() or set(inputs) != {v.symbol for v in candidates}:
        raise ValueError("missing or extra factor observations")
    ranks = stocks._scores(pool)[0]["income"]
    names, _ = stocks._head(ranks)
    head = tuple(Pick(s, pool[s].industry, pool[s].z, "income") for s in names)
    sizes = Counter(v.industry for v in pool.values())
    returns = {}
    for s, v in pool.items():
        f = factors[s]
        if (
            f.momentum_60 != v.momentum_60
            or f.liquidity_20 != v.liquidity
            or f.volatility_20 != v.volatility
        ):
            raise ValueError("market factors disagree with the H cross-section")
        returns[s] = _units(v.momentum_60)
    observations = []
    for p in head:
        s = p.symbol
        b = factors[s].beta_60
        peers = None if p.industry == stocks.UNKNOWN else sizes[p.industry] - 1
        observations.append(
            Observation(ranks[s], returns[s], None if b is None else _units(b), peers)
        )
    total = sum(returns.values())
    original, queues = _gates(head, observations, len(pool), total)
    return BetaDay(
        day,
        queues,
        head,
        original,
        tuple(observations),
        len(pool),
        total,
        sum(v.yield_score is not None for v in pool.values()),
        digest(tuple(pool)),
        digest([(s, inputs[s]) for s in pool]),
        digest(returns),
    )


def _contract():
    return dict(
        version=VERSION,
        snapshot=SNAPSHOT,
        source=reference.SOURCE,
        panel=reference.prior.PANEL,
        release=lake_market.src.TAG,
        window=60,
        limit=stocks.LIMIT,
        research_only=True,
        automatic_promotion=False,
        pit_verified=False,
    )


def _summary(daily, menus):
    if not daily or list(daily) != sorted(daily) or list(daily) != list(menus):
        raise ValueError("misaligned beta calendar")
    counts = {k: dict(selected=0, empty_days=0, few_peers=0) for k in ("H", *ARMS)}
    differences = {key: dict(days=0, added=0, removed=0) for key in PAIRS}
    totals = Counter()
    before, after, inputs, signals = [], [], [], []
    for d, row in daily.items():
        menu = menus[d]
        close = menu.close
        original, queues = _gates(row.head, row.observations, row.eligible, row.total)
        scores = [(p.symbol, x.score) for p, x in zip(row.head, row.observations, strict=True)]
        if (
            row.day != d
            or menu.day != d
            or row.eligible != close.eligible
            or row.dividends != close.dividends
            or row.inputs_sha256 != close.inputs_sha256
            or original != row.original
            or original != close["income"]
            or len(row.head) != min(row.eligible, stocks.LIMIT)
            or len({p.symbol for p in row.head}) != len(row.head)
            or scores != sorted(scores, key=lambda x: (x[1], x[0]))
            or any(p.source != "income" or p.score is not None for p in row.head)
            or tuple(row.queues) != ARMS
            or queues != row.queues
        ):
            raise ValueError("changed H pool, shortlist or beta gate")
        few = {
            p.symbol
            for p, x in zip(row.head, row.observations, strict=True)
            if x.peers is not None and x.peers < 5
        }
        totals.update(
            eligible=row.eligible,
            head=len(row.head),
            few_peers=len(few),
            unknown_industry=sum(x.peers is None for x in row.observations),
            no_market=int(row.eligible == 1),
            missing_beta=sum(x.beta is None and row.eligible > 1 for x in row.observations),
        )
        by_name = {"H": set(original), **{name: set(seq) for name, seq in queues.items()}}
        for name, picks in by_name.items():
            counts[name]["selected"] += len(picks)
            counts[name]["empty_days"] += not picks
            counts[name]["few_peers"] += sum(p.symbol in few for p in picks)
        for key, (a, b) in PAIRS.items():
            differences[key]["days"] += by_name[a] != by_name[b]
            differences[key]["added"] += len(by_name[a] - by_name[b])
            differences[key]["removed"] += len(by_name[b] - by_name[a])
        before.append((d, digest(scores)))
        after.append((d, digest(stocks._projection(original))))
        inputs.append(
            (
                d,
                row.eligible,
                row.total,
                row.dividends,
                row.inputs_sha256,
                row.returns_sha256,
                row.observations,
            )
        )
        signals.append((d, row.head, row.original, *row.queues.values()))
    proof = dict(
        **_contract(),
        **totals,
        sessions=len(daily),
        counts=counts,
        differences=differences,
        pool_sha256=digest([(d, x.pool_sha256) for d, x in daily.items()]),
        before_sha256=digest(before),
        after_sha256=digest(after),
        inputs_sha256=digest(inputs),
        signal_sha256=digest(signals),
    )
    return dict(proof, proof_sha256=digest(proof))


def validate_proof(proof):
    """Check the portable receipt without opening either archive or market."""
    try:
        days, head = proof["sessions"], proof["head"]
        counts, differences = proof["counts"], proof["differences"]
        keys = ("eligible", "head", "few_peers", "unknown_industry", "no_market", "missing_beta")
        nums = [days, *(proof[k] for k in keys)]
        for row in (*counts.values(), *differences.values()):
            nums.extend(row.values())
        hashes = ("pool_sha256", "before_sha256", "after_sha256", "inputs_sha256", "signal_sha256")
        if (
            any(type(proof[k]) is not type(v) or proof[k] != v for k, v in _contract().items())
            or days != stocks.panel.venue.SAMPLE
            or any(type(n) is not int or n < 0 for n in nums)
            or not proof["few_peers"] + proof["unknown_industry"] <= head <= proof["eligible"]
            or proof["no_market"] > days
            or head > proof["no_market"] + (days - proof["no_market"]) * stocks.LIMIT
            or set(counts) != {"H", *ARMS}
            or differences.keys() != PAIRS.keys()
            or any(not re.fullmatch("[0-9a-f]{64}", proof[h]) for h in hashes)
            or proof["proof_sha256"]
            != digest({k: v for k, v in proof.items() if k != "proof_sha256"})
        ):
            raise ValueError("inconsistent beta proof")
        for item in counts.values():
            active = days - item["empty_days"]
            if not (
                0 <= active <= item["selected"] <= min(head, active * stocks.LIMIT)
                and item["few_peers"] <= min(proof["few_peers"], item["selected"])
            ):
                raise ValueError("inconsistent beta coverage")
        usable = head - proof["missing_beta"] - proof["no_market"]
        for key, (a, b) in PAIRS.items():
            changes = differences[key]
            added, removed, changed = changes["added"], changes["removed"], changes["days"]
            left, right = counts[a], counts[b]
            if not (
                left["selected"] - added == right["selected"] - removed >= 0
                and left["selected"] + removed <= head
                and -removed <= left["few_peers"] - right["few_peers"] <= added
                and abs(left["empty_days"] - right["empty_days"]) <= changed <= days
                and changed <= added + removed <= min(usable, changed * stocks.LIMIT)
            ):
                raise ValueError("inconsistent beta differences")
    except (KeyError, AttributeError, TypeError) as exc:
        raise ValueError("malformed beta proof") from exc


def verify(daily, menus, proof):
    validate_proof(proof)
    if _summary(daily, menus) != proof:
        raise ValueError("changed beta signals")


def prepare(history, menus, *, progress=None):
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the frozen beta snapshot")
    days = history.days[-stocks.panel.venue.SAMPLE :]
    if list(menus) != days:
        raise ValueError("different H menu calendar")
    daily = {}

    def observe(day, candidates, inputs, trends, factors):
        if day in daily or day not in menus:
            raise ValueError("unexpected beta session")
        daily[day] = decide(day, candidates, inputs, factors)

    source = stocks.panel.stream(
        history,
        observe,
        selection_inputs=True,
        full_factors=True,
        progress=progress,
    )
    proof = _summary(daily, menus)
    validate_proof(proof)
    archive = reference.prior.third_control()["rules"]["panel"]
    baseline = archive["arms"]["income"]
    if (
        digest(source) != reference.SOURCE
        or digest(archive) != reference.prior.PANEL
        or digest(archive["panel"]) != reference.SOURCE
        or source["calendar_sha256"] != digest(days)
        or archive["pool_sha256"] != proof["pool_sha256"]
        or baseline["before_sha256"] != proof["before_sha256"]
        or baseline["after_sha256"] != proof["after_sha256"]
        or baseline["before"] != proof["head"]
        or baseline["after"] != proof["counts"]["H"]["selected"]
    ):
        raise ValueError("changed H archive, universe or top sixteen")
    return MappingProxyType(daily), proof
