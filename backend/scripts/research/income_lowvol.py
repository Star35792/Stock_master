"""As-of high-yield screens. The account and execution rules remain those of H."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date
from hashlib import sha256
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.strategies import income_lowvol as model
from app.strategies.income_valuation import shortlist
from scripts.research import (
    income_impact as market,
    lake_market,
    main_board_price_queues as stocks,
    mixed_policy_panel as reference,
)
from scripts.research.mixed_candidate_queue import Pick

NAME = "income_lowvol"
CONTROL = "income_yield_only"
SHORT = "income_lowvol_short"
ARMS = (NAME, CONTROL, SHORT)
PAIRS = ("G-R", "G-U", "U-R")
VERSION = "income_lowvol_v1"
SNAPSHOT = 131
digest = stocks.digest


class Screen(NamedTuple):
    eligible: int
    dividends: int
    original: tuple[str, ...]
    picks: tuple[Pick, ...]
    positive: frozenset[str]
    inputs_sha256: str


class LowVolDay(NamedTuple):
    day: date
    start: date
    queues: Mapping[str, tuple[Pick, ...]]
    original: tuple[str, ...]
    eligible: int
    dividends: int
    candidates: int
    complete: int
    excluded: tuple[tuple[str, int], ...]
    inputs_sha256: str


def screen(candidates):
    pool, _ = stocks._pool(candidates)
    ranks = stocks.twice_ranks(
        {s: -r.yield_score for s, r in pool.items() if r.yield_score is not None}
    )
    names = model.high_yield(ranks)
    positive = {s for s, r in pool.items() if r.momentum_60 > 0}
    # Reconstruct H independently on the same full pool before discarding it.
    low = stocks.twice_ranks({s: r.volatility for s, r in pool.items()})
    high = stocks.twice_ranks({s: r.liquidity.copy_negate() for s, r in pool.items()})
    original = shortlist({s: low[s] + high[s] for s in pool}, ranks, positive)
    return Screen(
        len(pool),
        len(ranks),
        original,
        tuple(Pick(s, pool[s].industry, pool[s].z, "income") for s in names),
        frozenset(positive.intersection(names)),
        digest([(s, pool[s].yield_score, pool[s].momentum_60) for s in names]),
    )


def _spans(screens):
    """Merge only the overlapping or adjacent requested windows for each stock."""
    positions = defaultdict(list)
    for i, item in enumerate(screens.values(), model.LONG):
        for pick in item.picks:
            positions[pick.symbol].append(i)
    for s, targets in sorted(positions.items()):
        start = 0
        for i in range(1, len(targets)):
            if targets[i] - targets[i - 1] > model.LONG + 1:
                yield s, targets[start:i]
                start = i
        yield s, targets[start:]


def _histories(days, screens):
    spans = tuple(_spans(screens))
    keys = [(s, d) for s, indices in spans for d in days[indices[0] - model.LONG : indices[-1] + 1]]
    with duckdb.connect(
        config={"threads": 2, "memory_limit": "2GB", "max_temp_directory_size": "0B"}
    ) as con:
        if not lake_market.install(con, lake_market.src.TAG):
            raise ValueError("missing low-volatility snapshot views")
        inputs, errors, evidence = market._inputs(con, days, keys)
    del keys
    reviews = {d: {} for d in screens}
    for s, indices in spans:
        start = indices[0] - model.LONG
        dates = days[start : indices[-1] + 1]
        # Merged intervals are disjoint. Release the current observations as we go.
        quotes = [inputs.pop((s, d), None) for d in dates]
        failures = [errors.pop((s, d), None) for d in dates]
        # Fixed-width source fingerprints allow each signal to bind exactly 241 rows,
        # even when a later appearance of the same symbol extends the read batch.
        hashes = b"".join(bytes.fromhex(evidence.pop((s, d))) for d in dates)
        for i, risk in model.risks(quotes, {j - start for j in indices}).items():
            lo = i - model.LONG
            reason = None
            if risk is None:
                # A price-only starting quote is valid. Later quotes need turnover.
                first = lo + int(quotes[lo] is not None)
                reason = next((e for e in failures[first : i + 1] if e), None)
                if reason not in market.ERRORS:
                    raise ValueError("unexplained low-volatility gap")
            stamp = sha256(hashes[lo * 32 : (i + 1) * 32]).hexdigest()
            reviews[dates[i]][s] = (risk, reason, stamp)
    return reviews


def decide(day, start, item, reviews):
    by_symbol = {p.symbol: p for p in item.picks}
    if by_symbol.keys() != reviews.keys() or any(
        (risk is None) != bool(reason) for risk, reason, _ in reviews.values()
    ):
        raise ValueError("inconsistent low-volatility candidate observations")
    observed = {s: value for s, (value, _, _) in reviews.items() if value is not None}
    excluded = Counter(reason for _, reason, _ in reviews.values() if reason)
    selections = model.select(tuple(by_symbol), observed, item.positive)
    queues = {
        k: tuple(by_symbol[s] for s in names) for k, names in zip(ARMS, selections, strict=True)
    }
    return LowVolDay(
        day,
        start,
        MappingProxyType(queues),
        item.original,
        item.eligible,
        item.dividends,
        len(by_symbol),
        len(observed),
        tuple(sorted(excluded.items())),
        digest((item.inputs_sha256, [(s, *reviews[s][1:]) for s in by_symbol])),
    )


def _contract():
    return dict(
        version=VERSION,
        snapshot=SNAPSHOT,
        source=reference.SOURCE,
        release=lake_market.src.TAG,
        window=model.LONG,
        short_window=model.SHORT,
        high_yield=model.HIGH_YIELD,
        low_variance=model.LOW_VARIANCE,
        limit=model.LIMIT,
        research_only=True,
        pit_verified=False,
        automatic_promotion=False,
    )


def _summary(daily):
    if not daily or list(daily) != sorted(daily):
        raise ValueError("invalid low-volatility calendar")
    counts = {k: dict(kept=0, head=0, selected=0, empty_days=0) for k in ARMS}
    differences = {pair: dict(lists=0, members=0) for pair in PAIRS}
    totals, excluded, signals, inputs = Counter(), Counter(), [], []
    days = list(daily)
    for i, (d, row) in enumerate(daily.items()):
        if (
            row.day != d
            or row.start >= d
            or (i >= model.LONG and row.start != days[i - model.LONG])
            or tuple(row.queues) != ARMS
            or len(row.original) != len(set(row.original))
            or len(row.original) > min(model.LIMIT, row.eligible)
            or not 0 <= row.complete <= row.candidates <= row.dividends <= row.eligible
            or row.candidates != min(row.dividends, model.HIGH_YIELD)
            or row.candidates != row.complete + sum(v for _, v in row.excluded)
        ):
            raise ValueError("inconsistent low-volatility coverage")
        totals.update(
            eligible=row.eligible,
            dividends=row.dividends,
            candidates=row.candidates,
            complete=row.complete,
            narrowed_days=int(row.complete > model.LOW_VARIANCE),
        )
        excluded.update(dict(row.excluded))
        queues = {}
        for label, name in zip("GRU", ARMS, strict=True):
            picks = queues[label] = row.queues[name]
            kept = row.complete if name == CONTROL else min(row.complete, model.LOW_VARIANCE)
            head = min(kept, model.LIMIT)
            if (
                len(picks) > head
                or len({p.symbol for p in picks}) != len(picks)
                or any(p.source != "income" or p.score is not None for p in picks)
                or (row.complete <= model.LOW_VARIANCE and picks != row.queues[CONTROL])
            ):
                raise ValueError("inconsistent low-volatility queue")
            counts[name]["kept"] += kept
            counts[name]["head"] += head
            counts[name]["selected"] += len(picks)
            counts[name]["empty_days"] += not picks
        for pair, diff in differences.items():
            left, right = queues[pair[0]], queues[pair[2]]
            diff["lists"] += left != right
            diff["members"] += set(left) != set(right)
        inputs.append((d, row.start, row.inputs_sha256, row.eligible, row.dividends, row.excluded))
        signals.append(
            (
                d,
                row.original,
                [[(p.symbol, p.industry, p.z) for p in seq] for seq in queues.values()],
            )
        )
    proof = dict(
        **_contract(),
        **totals,
        sessions=len(daily),
        excluded=dict(excluded),
        counts=counts,
        differences=differences,
        inputs_sha256=digest(inputs),
        signal_sha256=digest(signals),
    )
    return dict(proof, proof_sha256=digest(proof))


def validate_proof(proof):
    """Validate identities and stage counts without reading the market."""
    try:
        days, complete = proof["sessions"], proof["complete"]
        counts, changes = proof["counts"], proof["differences"]
        narrowed = proof["narrowed_days"]
        removed = complete - counts[NAME]["kept"]
        nums = [
            days,
            complete,
            narrowed,
            proof["eligible"],
            proof["dividends"],
            proof["candidates"],
            *proof["excluded"].values(),
        ]
        for item in (*counts.values(), *changes.values()):
            nums.extend(item.values())
        if (
            any(proof[k] != v for k, v in _contract().items())
            or days != stocks.panel.venue.SAMPLE
            or any(type(n) is not int or n < 0 for n in nums)
            or not proof["candidates"] <= proof["dividends"] <= proof["eligible"]
            or proof["candidates"] > days * model.HIGH_YIELD
            or proof["candidates"] != complete + sum(proof["excluded"].values())
            or not proof["excluded"].keys() <= market.ERRORS
            or set(counts) != set(ARMS)
            or set(changes) != set(PAIRS)
            or counts[CONTROL]["kept"] != complete
            or counts[NAME]["kept"] != counts[SHORT]["kept"]
            or not narrowed * model.LOW_VARIANCE
            <= counts[NAME]["kept"]
            <= model.LOW_VARIANCE * days
            or not narrowed <= removed <= narrowed * (model.HIGH_YIELD - model.LOW_VARIANCE)
            or len({item["head"] for item in counts.values()}) != 1
            # All screens restore the original yield order, so any change alters membership.
            or any(not v["members"] == v["lists"] <= narrowed for v in changes.values())
            or any(
                not re.fullmatch("[0-9a-f]{64}", proof[h])
                for h in ("inputs_sha256", "signal_sha256")
            )
            or proof["proof_sha256"]
            != digest({k: v for k, v in proof.items() if k != "proof_sha256"})
        ):
            raise ValueError("inconsistent low-volatility proof")
        for item in counts.values():
            active = days - item["empty_days"]
            if not (
                active <= item["selected"] <= active * model.LIMIT
                and item["selected"] <= item["head"] <= min(item["kept"], days * model.LIMIT)
            ):
                raise ValueError("inconsistent low-volatility funnel")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed low-volatility proof") from exc


def verify(daily, proof):
    validate_proof(proof)
    if _summary(daily) != proof:
        raise ValueError("changed low-volatility signals")


def prepare(history, *, progress=None):
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the frozen low-volatility snapshot")
    days = history.days[-(stocks.panel.venue.SAMPLE + model.LONG) :]
    if len(days) != stocks.panel.venue.SAMPLE + model.LONG or days != sorted(set(days)):
        raise ValueError("incomplete low-volatility prehistory")
    screens = {}

    def observe(day, candidates):
        screens[day] = screen(candidates)

    source = stocks.panel.stream(history, observe, progress=progress)
    if digest(source) != reference.SOURCE or list(screens) != days[model.LONG :]:
        raise ValueError("changed low-volatility source or calendar")
    reviews = _histories(days, screens)
    daily = MappingProxyType(
        {d: decide(d, days[i], item, reviews[d]) for i, (d, item) in enumerate(screens.items())}
    )
    proof = _summary(daily)
    validate_proof(proof)
    return daily, proof
