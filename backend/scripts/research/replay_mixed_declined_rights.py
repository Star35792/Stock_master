"""Replay only the rights-blocked first-round accounts. Never alter their archived results."""

from collections import Counter
from dataclasses import asdict
from decimal import ROUND_HALF_EVEN, localcontext

from scripts.research import (
    compare_mixed_index as archive,
    mixed_declined_rights as rights,
    replay_mixed_accounts as first,
)

VERSION = "mixed_non_subscription_replay_v1"
venue, issuer = first.venue, rights.issuer
digest = venue.replay.digest
# Window 0 is the continuous account. Counts include both cost schedules.
EXPECTED = {
    (0, "600030.SH"): 30, (0, "601916.SH"): 22, (0, "601015.SH"): 2,
    (1, "601015.SH"): 2, (2, "600030.SH"): 4, (3, "601916.SH"): 30,
}


def _contract(result, h, distribution):
    first.verify_plan()
    h.verify()
    expected = dict(
        version=first.VERSION, plan=first.PLAN, data=h.proof, issuer=asdict(distribution),
        fill_version=first.orders.VERSION, book_version=first.ledger.VERSION,
        metrics=first.ledger.metrics.VERSION, pairs_version=first.pairs.VERSION,
        rules=dict(plan=first.PLAN, rank=first.ranks.VERSION), names=first.ranks.NAMES,
        intervals=first.pairs.INTERVALS, offsets=first.pairs.OFFSETS,
        capital=first.ledger.INITIAL, costs=[m.contract() for m in first.orders.TARIFFS],
    )
    if (
        distribution.sha256 != first.PRICE_PROOF or h.funds.sha256 != h.proof["funds"]
        or digest(expected) != digest({k: result[k] for k in expected})
    ):
        raise ValueError("different first-round inputs, setup or fee contract")
    return expected


def _targets(result, days, *, names=None, expected=None, actions=None):
    actions = issuer.ACTIONS if actions is None else actions
    by_reason = {
        f"unsupported held action for {s} on {d}": (s, d) for s, d in actions
    }
    grid = first.settings(first.ranks.NAMES if names is None else names)
    spans = [days, *(days[i:i+first.BLOCK] for i in range(0, len(days), first.BLOCK))]
    groups, counts = [], Counter()
    windows = [result["continuous"], *result["windows"]]
    for w, (ds, window) in enumerate(zip(spans, windows, strict=True)):
        if (
            window["sessions"] != len(ds) or window["calendar_sha256"] != digest(ds)
            or (window["start"], window["end"]) != (str(ds[0]), str(ds[-1]))
        ):
            raise ValueError("misaligned rights window")
        selected = []
        for setup, row in zip(grid, window["accounts"], strict=True):
            if (
                any(row[k] != v or type(row[k]) is not type(v) for k, v in asdict(setup).items())
                or row["first_signal"] != str(ds[setup.offset])
            ):
                raise ValueError("changed first-round setup or first signal")
            key = by_reason.get(row.get("blocked"))
            if key is None:
                continue
            age = row["completed_closes"]
            if (
                setup.supplemental or type(age) is not int or not setup.offset < age < len(ds)
                or ds[age] != key[1]
            ):
                raise ValueError("inconsistent first rights blockage")
            counts[w, key[0]] += 1
            selected.append((ds, setup, key, row))
        groups.append(selected)
    if counts != (EXPECTED if expected is None else expected):
        raise ValueError("unexpected set of affected accounts")
    return groups


def _prefix(book):
    # Snapshot immediately before the ex-date open. Call the parent balance checks here
    # because the derived ledger deliberately refuses to finalize an outstanding issue.
    state = dict(
        setup=asdict(book.setup), days=book.days, equity=book.equity, invested=book.invested,
        holdings=book.holdings, prices=book.prices, cash=book.cash, fees=book.fees,
        stock_cash=book.stock_cash, fund_cash=book.fund_cash, fund_exposure=book.fund_exposure,
        fills=book.fills, log=book.log, pending=[asdict(x) for x in book.pending],
        plan=None if book.plan is None else [(k, asdict(v)) for k, v in book.plan.items()],
        audit=book.audit, stock=rights.stocks.Ledger.summary(book.stocks),
        lots={s: [asdict(x) for x in lots] for s, lots in book.stocks.tax.lots.items()},
        fund=book.funds.summary(), recorded=sorted(book.funds._recorded.items()),
        payments=[(d, tuple(v)) for d, v in sorted(book.funds._payments.items())],
    )
    # A conditional order can survive to the next open even with identical cash and shares.
    extra = getattr(book, "rights_prefix", None)
    if extra is not None and (conditional := extra()) is not None:
        state.update(conditional=conditional)
    return digest(state)


class _Path:
    def __init__(self, h, proofs, days, setup, key, row, *, book_class=None, ledger_class=None):
        self.days, self.key, self.original = days, key, row.copy()
        self.age = row["completed_closes"]
        make = first.ledger.Book if book_class is None else book_class
        self.control = make(setup, h.funds)
        self.book = make(setup, h.funds)
        self.book.stocks = (rights.Ledger if ledger_class is None else ledger_class)(proofs)
        self.prefix = None

    def required(self):
        names = self.book.required()
        return names | self.control.required() if self.control else names

    def step(self, market, candidates):
        if self.control is not None:
            s, ex = self.key
            if market.day == ex:
                if self.control.failure or self.book.failure:
                    raise ValueError("account already interrupted before expected rights issue")
                self.prefix = _prefix(self.control)
                if (
                    self.control.days != self.days[:self.age] or not self.control.holdings.get(s)
                    or self.prefix != _prefix(self.book)
                ):
                    raise ValueError("strict control and rights account diverged before ex date")
            self.control.step(market, candidates)
            if market.day == ex:
                if (
                    not self.control.failure
                    or digest(self.control.outcome(self.days)) != digest(self.original)
                ):
                    raise ValueError("failed to reproduce original strict blockage")
                self.control = None
            elif self.control.failure:
                raise ValueError("earlier failure in strict control")
        self.book.step(market, candidates)
        if self.control is not None and self.book.failure:
            raise ValueError("earlier failure in rights account")

    def finish(self, window):
        book = self.book
        outcome = book.outcome(self.days)
        # An interrupted session can have posted an opening but no close. Count only closes.
        verified = [row.copy() for row in book.stocks._verified if row["day"] in book.days]
        ages = [self.days.index(row["day"]) for row in verified]
        if (
            self.control is not None or not self.prefix or not ages or ages[0] != self.age
            or ages != sorted(set(ages)) or verified[0]["symbol"] != self.key[0]
            or book.days != self.days[:len(book.days)]
            or ("blocked" not in outcome and outcome["declined"] != len(verified))
        ):
            raise ValueError("missing or shifted first verified decline")
        return dict(
            window=window, original=self.original, prefix_sha256=self.prefix, ages=ages,
            verified_declines=verified, outcome=outcome,
        )


def _replay(
    h, groups, distribution, proofs, prior_batches, progress, *,
    names=None, book_class=None, extra_stocks=None, queues=None, ledger_class=None,
):
    if (extra_stocks is None) != (queues is None):
        raise ValueError("incomplete stock panel or decision rule")
    names = first.ranks.NAMES if names is None else names
    days = h.days[-venue.SAMPLE:]
    paths = [[
        _Path(h, proofs, *args, book_class=book_class, ledger_class=ledger_class) for args in group
    ] for group in groups]
    i, batches = 0, []

    def active():
        return paths[0]+paths[1+i//first.BLOCK]

    def required():
        return set().union(*(p.required() for p in active()))

    options = {} if extra_stocks is None else {"extra_stocks": extra_stocks}
    source = venue.batches(h, required, start=days[0], distribution=distribution, **options)
    for batch, prior in zip(source, prior_batches, strict=True):
        proof = batch.proof
        if (
            not batch.days or batch.days != days[i:i+len(batch.days)]
            or (str(batch.days[0]), str(batch.days[-1]), len(batch.days))
            != (prior["start"], prior["end"], prior["sessions"])
            or (not i or proof["stock_universe"] == prior["stock_universe"])
            and digest(proof) != digest(prior)
        ):
            raise ValueError("unexpected market batch or changed observations")
        batches.append(proof)
        for day in batch.days:
            market = batch.day(day)
            if extra_stocks is None:
                candidates = first.ranks.queues(*h.tape[day], h.panel[day])
            else:
                extra = first._eligible(market, extra_stocks[day])
                candidates = queues(*h.tape[day], h.panel[day], extra)
            if tuple(candidates) != names or market.day != day:
                raise ValueError("misaligned decision day or candidate queues")
            for p in active():
                p.step(market, candidates)
            i += 1
        if progress is not None:
            progress(i, batch.days[-1], sum(bool(p.book.failure) for p in paths[0]))
    if i != len(days):
        raise ValueError("incomplete rights calendar")
    return [p.finish(w) for w, group in enumerate(paths) for p in group], batches


def run(result, h=None, *, progress=None):
    """Accept the decoded 1303 JSON. Return a separate ex-post sidecar, not a new baseline."""
    archive._source(result)
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        h = h or venue.history(first.load_market())
        distribution = first.distribution.load_distribution()
        contract = _contract(result, h, distribution)
        days = h.days[-venue.SAMPLE:]
        groups = _targets(result, days)
        proofs = issuer.load_rights()
        rows, batches = _replay(h, groups, distribution, proofs, result["batches"], progress)
        after = _contract(result, h, first.distribution.load_distribution())
        if (
            proofs != issuer.load_rights() or digest(contract) != digest(after)
            or len(rows) != sum(EXPECTED.values())
        ):
            raise ValueError("changed rights evidence or incomplete account paths")
        archive._source(result)
    changed_blocked = sum("blocked" in row["outcome"] for row in rows)
    return dict(
        version=VERSION, settlement=rights.VERSION, plan=first.PLAN, source_sha256=archive.SOURCE,
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, automatic_promotion=False,
        contract_sha256=digest(contract), rights=[asdict(proofs[k]) for k in sorted(proofs)],
        batches=batches, batches_sha256=digest(batches),
        prior_batches_sha256=digest(result["batches"]),
        affected=len(rows), completed=len(rows)-changed_blocked, changed_blocked=changed_blocked,
        rows_sha256=digest(rows), rows=rows,
    )
