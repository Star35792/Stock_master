"""Audit peer opportunities on unchanged H books before authorizing a replay."""

from collections import Counter
from datetime import date
from decimal import Context, localcontext
from itertools import product

from scripts.research import (
    pure_peer_switch as policy,
    replay_pure_rights as rights,
    replay_pure_stock as base,
)

SOURCE, PLAN, CONTROL = policy.VERSION, policy.PLAN, policy.CONTROL
BODY = "8fd6fe7869b1850861bb17370f001b3a69c52b933ab36ce29bf7df08311169d8"
SCOPE_VERSION = "pure_peer_switch_coverage_v2"
study, digest, encoded = base.study, base.digest, base.encoded
LAYERS = tuple(product((False, True), repeat=2))
STARTS = tuple(range(0, 961, 60))
LENGTH = 480
HOLD = "exit_daily"
BASE_RULES = "fde4da747c409ee5aa456bac5df99df2ec7c09f84d1eae947b9b8fba7d1bff69"
CONTROL_PATHS = "6274a0fe3263164c49ffedbc3e6b27326cdc0b5811392de4538b9a48dad610ac"
# Only 2227 (v2) drops the final close from all staggered decisions.
SCOPE = "664a991f89af065856030db38fae751d7a46a2cb943642542dcd0ef27dc80921"
INCLUDE_DOMINANCE = False
ACTIVE = (policy.DIRECT, policy.PRIMARY) if INCLUDE_DOMINANCE else (policy.DIRECT,)
NAMES = (*CONTROL, *ACTIVE)


def _authenticated(original, h, days, menus):
    if (
        base.archives._canonical(original) != BODY or tuple(original["names"]) != base.NAMES
        or original["rules"]["panel_sha256"] != base.PANEL
    ):
        raise ValueError("different peer experiment base archive")
    rules = rights._rules(original)
    rights.policy._contract(original, days, rules, base.report.SOURCE, base.NAMES, BODY)
    return rights._live(original, h, days, menus, base.Book)


def _name(extra, stress):
    return ("supplemental" if extra else "strict") + ("_stress" if stress else "_base")


def _terminal(book, market):
    """Honor prior orders and settlement; never create a signal or retry after this close."""
    if book.failure is not None:
        return
    try:
        book._opening(market)
        book._mark(market)
    except (study.ledger.UnsettledStockAction, study.ledger.replay.UnresolvedStockMark) as exc:
        book.failure = str(exc)
        return
    active = book.active
    if isinstance(active, policy.Policy) and active.sold:
        event, before = active.sold
        sale = event["sale"]
        tax = book.stocks._tax-before
        if tax < 0 or sale["day"] != market.day or event["symbol"] in book.holdings:
            raise ValueError("unmatched terminal sale")
        sale.update(tax=tax, net=sale["cash_change"]-tax)
        event["replacement"] = dict(
            status="end_of_window", symbol=event["evidence"]["candidate"], signal=None,
        )
        book.audit["peer_end_of_window"] += 1
        active.sold = None
    if book.pending:
        raise ValueError("pending order after last staggered auction")


class _Probe:
    """Read after the normal close. The untouched H book still owns every order."""

    def __init__(self, funds, offset, extra, stress, continuous):
        setup = study.ledger.Setup(HOLD, 60, offset, extra, stress)
        self.book = base.Book(setup, funds, trace=continuous and not offset and not stress)
        self.history, self.counts = policy.History(), Counter()

    def step(self, market, menus, *, terminal=False):
        book = self.book
        if terminal:
            _terminal(book, market)
            return None
        book.step(market, {HOLD: menus})
        if book.failure or len(book.days) <= book.setup.offset:
            return None
        lag = self.history.advance(book, market, menus)
        offer = self.history.choice(
            book, market, menus, book.equity[-1], lag, frozenset(), self.counts,
        )
        if isinstance(offer, str):
            self.counts[offer] += 1
            return None
        self.counts["direct"] += 1
        self.counts[offer["quality"]["status"]] += 1
        return offer


class _Cohort:
    def __init__(self, funds, days, start, offset, *, continuous):
        self.start, self.offset, self.continuous = start, offset, continuous
        self.days = days if continuous else days[start:start+LENGTH]
        self.probes = [_Probe(funds, offset, *case, continuous) for case in LAYERS]
        self.common = {policy.DIRECT: {}, policy.PRIMARY: {}}
        self.label = ("continuous" if continuous else "staggered", start, offset)

    def step(self, market, menu):
        terminal = not self.continuous and market.day == self.days[-1]
        offers = [p.step(market, menu, terminal=terminal) for p in self.probes]
        if None in offers:
            return
        keys = {(v["day"], v["old"], v["candidate"], v["industry"]) for v in offers}
        if len(keys) != 1:
            return
        day, old, new, sector = keys.pop()
        for name in self.common:
            if name == policy.PRIMARY and not all(
                v["quality"]["status"] == "dominant" for v in offers
            ):
                continue
            key = old, new, day.year
            if key not in self.common[name]:
                self.common[name][key] = dict(
                    cohort=self.label, start=str(self.days[self.offset]), day=str(day),
                    old=old, new=new, industry=sector, offers_sha256=digest(offers),
                )

    def proof(self, original):
        layers = {}
        for case, probe in zip(LAYERS, self.probes, strict=True):
            book = probe.book
            if self.continuous:
                expected = original[self.offset, *case]
                if digest(book.outcome(self.days)) != digest(expected):
                    raise ValueError("H control changed during peer opportunity audit")
                blocked = expected.get("blocked")
            else:
                blocked = book.failure
                if probe.counts["observations"] > len(self.days)-1:
                    raise ValueError("decision on final staggered close")
                if not blocked:
                    if book.days != self.days or probe.counts["observations"] != len(self.days)-1:
                        raise ValueError("incomplete staggered H observation")
                    try:
                        book.stocks.summary()
                    except study.ledger.UnsettledStockAction as exc:
                        blocked = str(exc)
            layers[_name(*case)] = dict(
                closes=len(book.days), blocked=blocked, counts=dict(probe.counts),
            )
        return dict(cohort=self.label, start=str(self.days[self.offset]), layers=layers)


def _support(events):
    old = {e["old"] for e in events}
    new = {e["new"] for e in events}
    signals = {date.fromisoformat(e["day"]).year for e in events}
    launches = {
        date.fromisoformat(e["start"]).year for e in events if e["cohort"][0] == "staggered"
    }
    industries = {e["industry"] for e in events}
    return dict(
        occurrences=len(events),
        unique_pair_years=len({(e["old"], e["new"], e["day"][:4]) for e in events}),
        incumbents=len(old), replacements=len(new), signal_years=sorted(signals),
        industries=sorted(industries), staggered_years=sorted(launches),
        enough=(
            len(old) >= 10 and len(new) >= 5 and len(signals) >= 3
            and len(industries) >= 3 and len(launches) >= 4
        ),
    )


def _coverage(h, menus, days, distribution, original, progress):
    groups = [
        _Cohort(h.funds, days, 0, i, continuous=True) for i in study.pairs.OFFSETS
    ] + [_Cohort(h.funds, days, i, 0, continuous=False) for i in STARTS]
    position, batches = 0, []

    def active():
        return [g for g in groups if g.start <= position < g.start+len(g.days)]

    def required():
        return set().union(*(p.book.required() for g in active() for p in g.probes))

    for batch in study.venue.batches(
        h, required, start=days[0], distribution=distribution, extra_stocks=menus,
    ):
        if not batch.days or batch.days != days[position:position+len(batch.days)]:
            raise ValueError("misaligned peer audit batch")
        batches.append(batch.proof)
        for d in batch.days:
            market = batch.day(d)
            menu = study._eligible(market, menus[d])
            for group in active():
                group.step(market, menu)
            position += 1
        if progress:
            progress(position, batch.days[-1], sum(
                bool(p.book.failure) for g in groups for p in g.probes
            ))
    if position != len(days):
        raise ValueError("incomplete peer audit history")
    rights.policy._batches(original, days, encoded(batches), True)
    reference = {
        (r["offset"], r["supplemental"], r["stress"]): r
        for r in original["continuous"]["accounts"] if r["name"] == HOLD and r["interval"] == 60
    }
    events = {name: [item for g in groups for item in g.common[name].values()]
              for name in (policy.DIRECT, policy.PRIMARY)}
    cohorts = [g.proof(reference) for g in groups]
    support = {name: _support(records) for name, records in events.items()}
    return encoded(dict(
        version=SCOPE_VERSION, plan=PLAN, source_sha256=BODY, panel_sha256=base.PANEL,
        **rights.policy.FLAGS, automatic_promotion=False, zero_return_screen=True,
        tariff="huaxin", costs=original["costs"], calendar_sha256=digest(days),
        batches_sha256=digest(batches), control_accounts=len(reference),
        cohorts=cohorts, cohorts_sha256=digest(cohorts),
        events=events, events_sha256=digest(events),
        support=support, include_dominance=support[policy.PRIMARY]["enough"],
    ))


def coverage(h, menus, original, *, progress=None):
    """Run under a market read lock. No returns or directional comparisons are returned."""
    days = h.days[-study.venue.SAMPLE:]
    with localcontext(Context(prec=28)):
        live = _authenticated(original, h, days, menus)
        result = _coverage(h, menus, days, live[0], original, progress)
        if live != _authenticated(original, h, days, menus):
            raise ValueError("changed peer market or panel during coverage")
        return result


def _check_scope(scope):
    if (
        not SCOPE or base.archives._canonical(scope) != SCOPE
        or scope["source_sha256"] != BODY or scope["panel_sha256"] != base.PANEL
        or scope["version"] != SCOPE_VERSION or scope["plan"] != PLAN
        or scope["control_accounts"] != 80 or len(scope["cohorts"]) != 37
        or scope["zero_return_screen"] is not True or scope["tariff"] != "huaxin"
        or scope["cohorts_sha256"] != digest(scope["cohorts"])
        or scope["events_sha256"] != digest(scope["events"])
        or scope["include_dominance"] is not INCLUDE_DOMINANCE
        or scope["support"][policy.PRIMARY]["enough"] is not INCLUDE_DOMINANCE
        or scope["support"] != {k: _support(v) for k, v in scope["events"].items()}
    ):
        raise ValueError("unverified peer opportunity coverage")


def rules(original):
    """The report's active arm is descriptive only when the sole primary was stopped."""
    if not SCOPE or digest(original) != BASE_RULES:
        raise ValueError("different original B or missing peer scope")
    config = encoded(original)
    exits = {**base.signals.contract(), **policy.contract()}
    current = policy.PRIMARY if INCLUDE_DOMINANCE else policy.DIRECT
    config.update(
        plan=PLAN, primary=current, signal_primary=current, requested_primary=policy.PRIMARY,
        primary_tested=INCLUDE_DOMINANCE, diagnostic_only=not INCLUDE_DOMINANCE,
        base_plan=original["plan"], base_rules_sha256=BASE_RULES, peer_scope_sha256=SCOPE,
        exits={name: exits[name] for name in NAMES[2:]},
    )
    return config


def validate(result):
    config = result["rules"]
    initial = base.rules(config["panel"], config["legacy_checks"])
    if (
        tuple(result["names"]) != NAMES or result["plan"] != PLAN
        or result["base_original_sha256"] != BODY
        or digest(result["personal_checks"]) != CONTROL_PATHS
        or digest(config) != digest(rules(initial))
        or base.report.paired._digest(result["costs"]) != base.report.paired.PERSONAL_FEES
    ):
        raise ValueError("different peer controls, fees, names or screen")


def queues(rows, ids, panel, extra):
    return dict.fromkeys(NAMES, extra)


class Book(base.Book):
    def __init__(self, setup, market, *, trace=False):
        if setup.name not in NAMES:
            raise ValueError("unregistered or stopped peer account")
        super().__init__(setup, market, trace=trace)
        if setup.name in ACTIVE:
            self.active = policy.Policy(setup.name)

    def rights_prefix(self):
        if isinstance(self.active, policy.Policy):
            return self.active.prefix()
        return super().rights_prefix()


def personal(h, menus, original, scope, *, progress=None):
    _check_scope(scope)
    days = h.days[-study.venue.SAMPLE:]
    live = _authenticated(original, h, days, menus)
    config = rules(original["rules"])
    raw = study.replay(
        h, names=NAMES, queues=queues, proof=config, progress=progress,
        book_class=Book, extra_stocks=menus,
    )
    if live != _authenticated(original, h, days, menus):
        raise ValueError("peer replay evidence changed")
    _check_scope(scope)
    raw.update(version=SOURCE, plan=PLAN, automatic_promotion=False)
    result = encoded(raw)
    del raw
    for k in (
        "data", "issuer", "capital", "costs", "fill_version", "book_version",
        "metrics", "pairs_version", "intervals", "offsets",
    ):
        if result[k] != original[k]:
            raise ValueError("changed peer account assumptions")
    for fresh, prior in zip(
        [result["continuous"], *result["windows"]],
        [original["continuous"], *original["windows"]], strict=True,
    ):
        if any(fresh[k] != prior[k] for k in ("start", "end", "sessions", "calendar_sha256")):
            raise ValueError("different peer comparison period")
    result["personal_checks"] = base.verify_paths(result, original, CONTROL)
    result["base_original_sha256"] = BODY
    base.report._contract(result)
    return result
