"""Dated dividend valuation signals and matched controls on the frozen H universe."""

import re
from collections import Counter
from collections.abc import Mapping
from datetime import date
from functools import lru_cache
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.strategies import income_valuation as model
from scripts.research import (
    income_demand as quotes,
    lake_market,
    main_board_price_queues as stocks,
    mixed_policy_panel as reference,
    pure_stock_selection as original,
)
from scripts.research.mixed_candidate_queue import Pick

NAME, CONTROL = "income_valuation", "income_valuation_coverage"
PRICE, LATEST = "income_valuation_price", "income_valuation_latest"
ARMS = (NAME, CONTROL, PRICE, LATEST)
VERSION = "income_valuation_v1"
SNAPSHOT = 131
YEARS = tuple(range(2018, 2026))
PAIRS = ("Q-N", "Q-P", "Q-Y", "P-N", "Y-N", "N-H")
digest = stocks.digest


class YearEnd(NamedTuple):
    day: date
    prices: Mapping[str, int]
    gaps: Mapping[str, str]
    sha256: str


class ValuationDay(NamedTuple):
    day: date
    queues: Mapping[str, tuple[Pick, ...]]
    missing: Mapping[str, tuple[str, ...]]
    original: tuple[str, ...]
    eligible: int
    complete: int
    excluded: tuple[tuple[str, int], ...]
    anchors: tuple[tuple[date, str], ...]
    inputs_sha256: str


def _year_ends(con, days):
    # _inputs checks the entire ordered calendar against both exchanges. Only the
    # exact year-end keys are queried for bars, never a stock's last available day.
    ends = {d.year: d for d in days if d.year in YEARS}
    if tuple(ends) != YEARS or any(d.month != 12 for d in ends.values()):
        raise ValueError("missing year-end calendar")
    catalog = quotes.scope.catalog(con)
    symbols = sorted(s for s in catalog.master if quotes.scope.ordinary(s))
    keys = [(s, d) for s in symbols for d in ends.values() if catalog.master[s].valid(d)]
    rows, gaps, evidence = quotes._inputs(con, days, keys)
    result = {}
    for year, d in ends.items():
        prices = {s: v[d].close_fen for s, v in rows.items() if d in v}
        lost = {s: reason for (s, t), reason in gaps.items() if t == d}
        proof = digest((catalog.sha256, d, [(s, h) for (s, t), h in evidence.items() if t == d]))
        result[year] = YearEnd(d, MappingProxyType(prices), MappingProxyType(lost), proof)
    return result


def decide(day, candidates, inputs, ends, *, basis=model.basis):
    pool, _ = stocks._pool(candidates)
    if set(inputs) != {v.symbol for v in candidates}:
        raise ValueError("incomplete valuation inputs")
    years = range(day.year - 3, day.year)
    window = tuple(ends[y] for y in years)
    if any(e.day.year != y or e.day.month != 12 for y, e in zip(years, window, strict=True)):
        raise ValueError("wrong valuation year")
    low = stocks.twice_ranks({s: v.volatility for s, v in pool.items()})
    high = stocks.twice_ranks({s: v.liquidity.copy_negate() for s, v in pool.items()})
    common = {s: low[s] + high[s] for s in pool}
    positive = {s for s, v in pool.items() if v.momentum_60 > 0}
    # Use H's validation before filtering or memoizing. Missing year-end quotes
    # cannot hide a changed payout, current close or original yield.
    income = original._terms(pool, inputs)[0]
    values, excluded = {}, Counter()
    for s in pool:
        close, annual, _ = inputs[s]
        if annual is None:
            excluded["no_cash_history"] += 1
            continue
        for end in window:
            if s not in end.prices:
                excluded[end.gaps.get(s, "outside_listing")] += 1
                break
        else:
            terms = basis(annual, tuple(e.prices[s] for e in window))
            scores = terms.at(close)
            if scores[1] != income[s]:
                raise ValueError("annual cash and original yield disagree")
            values[s] = scores

    def select(column):
        return model.shortlist(common, stocks.twice_ranks(column), positive)

    queues, missing = {}, {}
    for i, name in enumerate(ARMS):
        names = select({s: -scores[i] for s, scores in values.items()})
        queues[name] = tuple(Pick(s, pool[s].industry, pool[s].z, "income") for s in names)
        missing[name] = tuple(s for s in names if s not in values)
    return ValuationDay(
        day,
        MappingProxyType(queues),
        MappingProxyType(missing),
        select({s: -v for s, v in income.items()}),
        len(pool),
        len(values),
        tuple(sorted(excluded.items())),
        tuple((e.day, e.sha256) for e in window),
        digest(
            [
                (s, v.industry, v.volatility, v.liquidity, v.momentum_60, inputs[s])
                for s, v in pool.items()
            ]
        ),
    )


def _summary(daily):
    if not daily or list(daily) != sorted(daily):
        raise ValueError("invalid valuation calendar")
    counts = {n: dict(selected=0, missing=0, empty_days=0) for n in ARMS}
    differences = {k: dict(lists=0, members=0) for k in PAIRS}
    excluded, ends, signals = Counter(), {}, []
    eligible = complete = 0
    for day, row in daily.items():
        if (
            row.day != day
            or tuple(row.queues) != ARMS
            or tuple(row.missing) != ARMS
            or not 0 <= row.complete <= row.eligible
            or len(set(row.original)) != len(row.original)
            or len(row.original) > min(row.eligible, 16)
            or row.complete + sum(n for _, n in row.excluded) != row.eligible
            or tuple(d.year for d, _ in row.anchors) != tuple(range(day.year - 3, day.year))
        ):
            raise ValueError("inconsistent valuation day")
        for d, h in row.anchors:
            if ends.setdefault(d.isoformat(), h) != h:
                raise ValueError("year-end evidence changed")
        eligible += row.eligible
        complete += row.complete
        excluded.update(dict(row.excluded))
        queues, picks_for_digest = {"H": row.original}, []
        coverage = {}
        for letter, name in zip("QNPY", ARMS, strict=True):
            picks, gaps = row.queues[name], row.missing[name]
            names = queues[letter] = tuple(p.symbol for p in picks)
            if (
                len(set(names)) != len(names)
                or len(names) > min(row.eligible, 16)
                or gaps != tuple(s for s in names if s in gaps)
                or len(gaps) > row.eligible - row.complete
                or len(names) - len(gaps) > row.complete
                or any(coverage.setdefault(s, s in gaps) != (s in gaps) for s in names)
                or any(p.source != "income" or p.score is not None for p in picks)
            ):
                raise ValueError("inconsistent valuation shortlist")
            counts[name]["selected"] += len(names)
            counts[name]["missing"] += len(gaps)
            counts[name]["empty_days"] += not names
            picks_for_digest.append(([(p.symbol, p.industry, p.z) for p in picks], gaps))
        for pair, changes in differences.items():
            left, right = queues[pair[0]], queues[pair[2]]
            changes["lists"] += left != right
            changes["members"] += set(left) != set(right)
        signals.append((day, row.original, picks_for_digest))
    proof = dict(
        version=VERSION,
        snapshot=SNAPSHOT,
        release=lake_market.src.TAG,
        source=reference.SOURCE,
        research_only=True,
        automatic_promotion=False,
        pit_verified=False,
        sessions=len(daily),
        year_ends=ends,
        eligible=eligible,
        complete=complete,
        excluded=dict(excluded),
        counts=counts,
        differences=differences,
        signal_sha256=digest(signals),
        inputs_sha256=digest(
            [
                (d, r.inputs_sha256, r.anchors, r.eligible, r.complete, r.excluded)
                for d, r in daily.items()
            ]
        ),
    )
    return dict(proof, proof_sha256=digest(proof))


def validate_proof(proof):
    """Check the archive's identities, coverage arithmetic and checksum without opening data."""
    try:
        total, complete, days = proof["eligible"], proof["complete"], proof["sessions"]
        counts, changes, ends = proof["counts"], proof["differences"], proof["year_ends"]
        nums = [total, complete, days, proof["snapshot"], *proof["excluded"].values()]
        for item in (*counts.values(), *changes.values()):
            nums.extend(item.values())
        if (
            proof["version"] != VERSION
            or proof["snapshot"] != SNAPSHOT
            or proof["release"] != lake_market.src.TAG
            or proof["source"] != reference.SOURCE
            or proof["research_only"] is not True
            or proof["automatic_promotion"] is not False
            or proof["pit_verified"] is not False
            or days != stocks.panel.venue.SAMPLE
            or any(type(n) is not int or n < 0 for n in nums)
            or total != complete + sum(proof["excluded"].values())
            or set(counts) != set(ARMS)
            or set(changes) != set(PAIRS)
            or tuple(sorted(date.fromisoformat(d).year for d in ends)) != YEARS
            or any(date.fromisoformat(d).month != 12 for d in ends)
            or any(
                not re.fullmatch("[0-9a-f]{64}", h)
                for h in (*ends.values(), proof["inputs_sha256"], proof["signal_sha256"])
            )
            or any(not v["members"] <= v["lists"] <= days for v in changes.values())
            or proof["proof_sha256"]
            != digest({k: v for k, v in proof.items() if k != "proof_sha256"})
        ):
            raise ValueError("invalid valuation evidence")
        for item in counts.values():
            active = days - item["empty_days"]
            selected, missing = item["selected"], item["missing"]
            if not (
                active <= selected <= min(total, active * 16)
                and missing <= min(selected, total - complete)
                and selected - missing <= complete
            ):
                raise ValueError("invalid valuation coverage")
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("malformed valuation evidence") from exc


def verify(daily, proof):
    validate_proof(proof)
    if _summary(daily) != proof:
        raise ValueError("valuation signals differ from the receipt")


def prepare(history, *, progress=None):
    """Keep only the small year-end cross sections and the four daily shortlists."""
    if lake_market._active.get() != SNAPSHOT:
        raise ValueError("requires the frozen valuation snapshot")
    with duckdb.connect(
        config={"threads": 2, "memory_limit": "2GB", "max_temp_directory_size": "0B"}
    ) as con:
        if not lake_market.install(con, lake_market.src.TAG):
            raise ValueError("missing valuation snapshot views")
        ends = _year_ends(con, history.days)
    daily = {}
    basis = lru_cache(maxsize=4096)(model.basis)

    def observe(day, candidates, inputs, trends):
        daily[day] = decide(day, candidates, inputs, ends, basis=basis)

    source = stocks.panel.stream(history, observe, selection_inputs=True, progress=progress)
    if (
        digest(source) != reference.SOURCE
        or list(daily) != history.days[-stocks.panel.venue.SAMPLE :]
    ):
        raise ValueError("changed valuation source or calendar")
    proof = _summary(daily)
    validate_proof(proof)
    return MappingProxyType(daily), proof
