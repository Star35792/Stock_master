"""Predeclared, paired 50,000 CNY accounts. Read market inputs, return research summaries."""

import json
from dataclasses import asdict
from decimal import Decimal as D
from itertools import product

from scripts.ingest import collect_603883_distribution as distribution
from scripts.ingest.industry_etf_market import load_market
from scripts.research import (
    mixed_account_market as venue,
    mixed_account_pairs as pairs,
    mixed_candidate_queue as ranks,
    mixed_cash_account as ledger,
    mixed_cash_orders as orders,
)

VERSION = "mixed_paired_1440_v1"
PLAN = "b646b48"
BLOCK = 240
PRICE_PROOF = "058637251c3bdf05167757b83fc3ccae8f1c26f77370176f2c89803fbd7e8d9d"


def settings(names):
    return [
        ledger.Setup(*key) for key in product(
            names, pairs.INTERVALS, pairs.OFFSETS, (False, True), (False, True),
        )
    ]


def accounts(h, names, *, trace, book_class=None):
    make = ledger.Book if book_class is None else book_class
    return [make(
        key, h.funds, trace=trace and not key.offset and not key.stress,
    ) for key in settings(names)]


def summarize(books, days, names):
    records = [b.outcome(days) for b in books]
    summary = pairs.describe(records, names=names)
    return dict(
        start=days[0], end=days[-1], sessions=len(days), calendar_sha256=venue.replay.digest(days),
        accounts=records, **{k: summary[k] for k in ("groups", "blocks", "pairs")},
    )


def verify_plan():
    if (
        pairs.PLAN != PLAN or pairs.REQUIRED != 11 or venue.SAMPLE != BLOCK*6
        or pairs.OFFSETS != tuple(range(0, 60, 3)) or pairs.INTERVALS != (20, 60)
        or ranks.NAMES != (
            "old", "low", "stable", "yield", "strength", "sector", "fund", "blend",
            "immediate", "scaled", "no_chip",
        ) or ledger.INITIAL != D(50000)
        or (orders.SEATS, orders.LOT, orders.SEAT, orders.SYMBOL, orders.INDUSTRY)
        != (8, 100, D(".125"), D(".20"), D(".40"))
    ):
        raise ValueError("unreviewed account plan")


def _eligible(market, extra):
    """Recheck close-time permission and industry for every extra positive stock."""
    checked = set()
    for queue in extra.values():
        for pick in queue:
            s = pick.symbol
            if s in checked:
                if market.industry(s) != pick.industry:
                    raise ValueError("conflicting extra stock labels")
                continue
            if (
                s in ledger.funds.INDUSTRIES or not market.record(s)[1]
                or market.industry(s) != pick.industry
            ):
                raise ValueError("changed extra stock status or industry")
            checked.add(s)
    return extra


def replay(h, *, names, queues, proof, progress=None, book_class=None, extra_stocks=None):
    """Read every batch once. All windows have independent shares, orders, tax and cash."""
    verify_plan()
    issuer = distribution.load_distribution()
    if issuer.sha256 != PRICE_PROOF:
        raise ValueError("issuer receipt changed")
    options = {} if book_class is None else {"book_class": book_class}
    tariffs = getattr(book_class, "tariffs", orders.TARIFFS)
    if tariffs not in (orders.TARIFFS, orders.HUAXIN):
        raise ValueError("unknown mixed-account tariffs")
    name = "huaxin" if tariffs == orders.HUAXIN else "legacy"
    if not isinstance(proof, dict) or proof.get("tariff", "legacy") != name:
        raise ValueError("account and research fee label disagree")
    h.verify_derived()
    days = h.days[-venue.SAMPLE:]
    continuous = accounts(h, names, trace=True, **options)
    rolling = []
    spans, markets, i = [], [], 0

    def required():
        return set().union(*(b.required() for group in (continuous, rolling) for b in group))

    if extra_stocks is not None and list(extra_stocks) != days:
        raise ValueError("unexpected additional stock calendar")
    for batch in venue.batches(
        h, required, start=days[0], distribution=issuer, extra_stocks=extra_stocks,
    ):
        markets.append(batch.proof)
        for day in batch.days:
            if day != days[i]:
                raise ValueError("cross-window calendar drift")
            if i % BLOCK == 0:
                rolling = accounts(h, names, trace=i+BLOCK == len(days), **options)
            market = batch.day(day)
            if extra_stocks is None:
                candidates = queues(*h.tape[day], h.panel[day])
            else:
                extra = _eligible(market, extra_stocks[day])
                candidates = queues(*h.tape[day], h.panel[day], extra)
            if tuple(candidates) != names:
                raise ValueError("unexpected policy names")
            for group in (continuous, rolling):
                for b in group:
                    b.step(market, candidates)
            i += 1
            if i % BLOCK == 0:
                spans.append(summarize(rolling, days[i-BLOCK:i], names))
                rolling = []
        if progress is not None:
            progress(i, batch.days[-1], sum(bool(b.failure) for b in continuous))
    if (
        i != len(days) or len(spans) != 6 or len(continuous) != len(names)*160
        or issuer != distribution.load_distribution()
    ):
        raise ValueError("incomplete windows or changed issuer evidence")
    h.verify()
    return dict(
        version=VERSION, plan=PLAN, research_only=True, ex_post=True,
        pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
        data=h.proof, issuer=asdict(issuer), batches=markets, rules=proof,
        fill_version=orders.VERSION, book_version=ledger.VERSION, metrics=ledger.metrics.VERSION,
        pairs_version=pairs.VERSION, names=names, offsets=pairs.OFFSETS, intervals=pairs.INTERVALS,
        capital=ledger.INITIAL, costs=[model.contract() for model in tariffs],
        continuous=summarize(continuous, days, names), windows=spans,
    )


def run(h=None, *, progress=None):
    h = h or venue.history(load_market())
    result = replay(
        h, names=ranks.NAMES, queues=ranks.queues, proof=dict(plan=PLAN, rank=ranks.VERSION),
        progress=progress,
    )
    # Over these particular sessions the positive subsequences of low and stable are equal.
    for window in [result["continuous"], *result["windows"]]:
        def rows(name, data=window):
            return [{k: v for k, v in row.items() if k != "name"} for row in data["accounts"]
                    if row["name"] == name]

        if rows("low") != rows("stable"):
            raise ValueError("identical positive ranks produced conflicting results")
    return result


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
