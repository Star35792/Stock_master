"""One sealed interruption cohort, applied separately to two authenticated entry views.

The caller owns read locks and archive authentication. Only recover and market_proof
need live data. No policy, price, eligibility, grant or subscription rule changes.
"""

from collections import Counter
from copy import deepcopy
from datetime import date
from decimal import Context, Inexact, localcontext
from itertools import product

from scripts.research import (
    disclosed_stock_journal as orders_audit,
    pure_entry_jinke_ledger as j,
    pure_stock_journal as journal,
    replay_pure_entry as entry,
    replay_pure_rights as rights_replay,
)

VERSION = "pure_entry_jinke_settlement_v1"
PLAN = "20261228-2151-pure-entry-jinke"
SOURCE = "379ecb27dd99a33700dcf28dc842046f0ef6939c35aa4eb7b52b5299bbb9982c"
RIGHTS = "61055f26aaaf7ceda3ec2f77d8ab5e3c19121b06b2f1829bc570823bb68c020f"
# The independently authenticated 2202 JSON, not a hash supplied by an in-memory caller.
SEALED = "23a00f391356181415e76b2d0d77a4d9fae2bb89933c7770ad006985fae5a9e4"
RECEIPTS = {
    "original": "82e9639c4c28c9c19f8e709a4517294aebcf5a3faaf4b5cec6df10f2bf8966ee",
    "prefix_sha256": "669acda074ba0212c74859d83e42a2f86ddf3f428aeb34c70d7f43f8b1f3b628",
    "usage": "ee53590f9f7c082ad04376759848dcb7b94dacdacf0be13d6ff5e3c584816eb7",
    "rows": "e2de818dbd94d370ddcba3d4988c630531dae3e650e043e6cf9476b0ebecf300",
}
AGE = 1129
OFFSETS = tuple(range(18, 58, 3))
market_proof = j.market_proof
policy, report = rights_replay.policy, rights_replay.comparison
first, venue = entry.study, entry.study.venue
digest, encoded = entry.digest, entry.encoded
NOW = entry.policy.NOW


def _windows(result):
    return [result["continuous"], *result["windows"]]


def _targets(result, days):
    """The strict rights selector excludes supplemental settlement. Both belong here."""
    expected = set(product((20, 60), OFFSETS, (False, True), (False, True)))
    if days[AGE-2:AGE+1] != [j.PRIOR, j.RECORD, j.EX]:
        raise ValueError("changed Jinke sessions")
    selected = []
    for window, span in enumerate(_windows(result)):
        for i, row in enumerate(span["accounts"]):
            if row.get("blocked") != j.BLOCK:
                continue
            key = tuple(row[k] for k in ("interval", "offset", "supplemental", "stress"))
            if (
                window or row["name"] != NOW or key not in expected
                or row["first_signal"] != str(days[row["offset"]])
                or row["completed_closes"] != AGE
                or set(row) != {*policy.KEYS, "blocked", "completed_closes"}
            ):
                raise ValueError("unexpected Jinke entrant, start or interruption")
            expected.remove(key)
            selected.append((i, row))
    if expected:
        raise ValueError("missing Jinke accounts")
    return selected


def _source(original, days):
    rules = rights_replay._rules(original)
    contract = policy._contract(original, days, rules, entry.SOURCE, entry.NAMES, SOURCE)
    groups = policy._targets(original, days, entry.NAMES)
    rights_replay._check_accounts(original, groups)
    return contract, _targets(original, days)


def _declined(original, rights, days, targets):
    if policy.archive._canonical(rights) != RIGHTS or rights["completed"] != 101:
        raise ValueError("different non-subscription archive")
    result = policy.apply(original, rights)
    if digest(_targets(result, days)) != digest(targets):
        raise ValueError("overlapping non-subscription and Jinke interruptions")
    report._check_scenario(_windows(result), result["non_subscription"])
    return result


class _Path:
    """A twin reproduces the sealed interruption and never participates in later decisions."""

    def __init__(self, h, days, target, binding):
        self.days = days
        self.index, self.original = target
        params = {k: self.original[k] for k in policy.KEYS if k != "first_signal"}
        setup = first.ledger.Setup(**params)
        self.control = entry.Book(setup, h.funds)
        self.book = entry.Book(setup, h.funds)
        self.book.stocks = j._Ledger(setup.supplemental, binding)
        self.prior = self.prefix = None

    def required(self):
        active = self.book.required()
        return active | self.control.required() if self.control else active

    def step(self, market, queues):
        day, book = market.day, self.book
        if self.control:
            if day == j.EX:
                self.prefix = policy.replay._prefix(self.control)
                if (
                    self.control.days != self.days[:self.original["completed_closes"]]
                    or not self.prior or j.balance(self.control) != self.prior
                    or self.prefix != policy.replay._prefix(book)
                    or book.stocks.registered != self.prior
                ):
                    raise ValueError("different pre-event Jinke books")
            self.control.step(market, queues)
            if day == j.EX:
                if (
                    self.control.failure != j.BLOCK
                    or digest(self.control.outcome(self.days)) != digest(self.original)
                ):
                    raise ValueError("Jinke control did not reproduce original interruption")
                self.control = None
            elif self.control.failure:
                raise ValueError("unexpected earlier failure of Jinke control")
        book.step(market, queues)
        if day <= j.EX and (book.failure or not book.days or book.days[-1] != day):
            raise ValueError("earlier or simultaneous failure of Jinke account")
        if day in (j.PRIOR, j.RECORD, j.EX):
            j.observe(market)
            balance = j.balance(book)
            mark = j.BARS[j.EX if day == j.EX else j.PRIOR][-1]
            if book.prices.get(j.SYMBOL) != mark:
                raise ValueError("changed Jinke holding mark")
            if day == j.PRIOR:
                self.prior = balance
            elif balance != self.prior:
                raise ValueError("changed Jinke shares or tax lots")
            elif day == j.RECORD:
                book.stocks.registered = balance
            elif not book.stocks.used:
                raise ValueError("Jinke entitlement was not settled")

    def finish(self):
        book = self.book
        if (
            self.control or not self.prefix or not book.stocks.used
            or book.days != self.days[:len(book.days)]
            or book.stocks._actions.count(book.stocks.used) != 1
            or any(s == j.SYMBOL and d in (j.RECORD, j.EX) for _, d, s, *_ in book.fills)
        ):
            raise ValueError("missing or duplicate Jinke resolution, calendar gap or fill")
        return dict(
            window=0, index=self.index, original=self.original, prefix_sha256=self.prefix,
            usage=book.stocks.used, outcome=book.outcome(self.days),
        )


def _replay(h, days, menus, distribution, targets, binding, progress):
    paths = [_Path(h, days, pair, binding) for pair in targets]

    def required():
        return set().union(*(p.required() for p in paths))

    batches, i = [], 0
    for batch in venue.batches(
        h, required, start=days[0], distribution=distribution, extra_stocks=menus,
    ):
        if not batch.days or batch.days != days[i:i+len(batch.days)]:
            raise ValueError("changed Jinke execution calendar")
        batches.append(batch.proof)
        for day in batch.days:
            market = batch.day(day)
            extra = first._eligible(market, menus[day])
            queues = entry.queues(*h.tape[day], h.panel[day], extra)
            if tuple(queues) != entry.NAMES or market.day != day:
                raise ValueError("misaligned Jinke queues")
            for path in paths:
                path.step(market, queues)
            i += 1
        if progress is not None:
            progress(i, batch.days[-1], sum(bool(p.book.failure) for p in paths))
    if i != len(days):
        raise ValueError("incomplete Jinke history")
    return encoded([p.finish() for p in paths]), encoded(batches)


class _Clock:
    def __init__(self, days):
        self.days = days
        self.index = {str(d): i for i, d in enumerate(days)}

    at = journal._Period.at


def _inventory(row, clock, held):
    """Reprice every fill and reconcile the buy-only inventory, charges and no-sale tax."""
    number = first.pairs._number
    log = row["journal"]
    inventory, entries = log["inventory"], log["entries"]
    lots = {s: item[0] for s, item in inventory.items()}
    if (
        len(entries) != len(inventory) or lots.keys() != {line[2] for line in entries}
        or journal.costs.holdings_sha256(lots) != row["holdings_sha256"]
        or lots.get(j.SYMBOL) != held or number(row["tax"]) != 0 or log["exits"]
    ):
        raise ValueError("changed Jinke inventory, dividend tax or sales")
    executions = [(a, b, s, n, None, price) for a, b, s, n, price in entries]
    with localcontext(Context(prec=28)):
        orders_audit._orders(row, clock, entries, [], Counter())
        journal._fees(row, clock, executions)
    pnl, gross = 0, 0
    for signal, stamp, s, n, price in entries:
        quantity, mark, paid = inventory[s]
        if (
            clock.at(stamp) != clock.at(signal)+1 or clock.at(signal) < row["offset"]
            or type(n) is not int or n <= 0 or n > quantity
            or (quantity != n and not row["grants"]) or number(paid) < 0 or number(mark) <= 0
            or s == j.SYMBOL and (n != held or stamp > str(j.PRIOR))
        ):
            raise ValueError("inconsistent Jinke holding, timing or mark")
        with localcontext(Context(prec=28)):
            trade = first.orders.quote(
                row["stress"], s, clock.days[clock.at(stamp)], "buy", number(price), n,
                tariffs=first.orders.HUAXIN,
            )
        pnl += quantity*number(mark)+number(paid)+trade.cash_change
        gross += number(paid)
    if pnl != number(row["stock_pnl"]) or gross != number(row["stock_gross"]):
        raise ValueError("different Jinke portfolio gains or dividends")


def _receipts(rows):
    return dict(
        rows=digest(rows),
        **{key: digest([row[key] for row in rows])
           for key in ("original", "prefix_sha256", "usage")},
    )


def _verify_rows(days, targets, rows, binding):
    spans, calendar = policy._periods(days), (days[-1]-days[0]).days
    clock = _Clock(days)
    twins = {}
    for (index, original), link in zip(targets, rows, strict=True):
        outcome, note = link["outcome"], link["usage"]
        expected = j.usage(binding, note["held"], note["lots_sha256"])
        if (
            type(link["window"]) is not int or link["window"] != 0
            or type(link["index"]) is not int or link["index"] != index
            or digest(link["original"]) != digest(original) or digest(expected) != digest(note)
            or not policy.SHA.fullmatch(link["prefix_sha256"])
            or not policy.SHA.fullmatch(note["lots_sha256"])
            or digest([original[k] for k in policy.KEYS])
            != digest([outcome[k] for k in policy.KEYS])
        ):
            raise ValueError("unmatched Jinke receipt, target or account")
        policy._balance(outcome, spans, len(days))
        report._values(outcome, calendar)
        if "blocked" in outcome:
            if (
                outcome["completed_closes"] <= original["completed_closes"]
                or set(outcome) != set(original) or outcome["blocked"] == j.BLOCK
            ):
                raise ValueError("unresolved or shifted Jinke interruption")
        else:
            _inventory(outcome, clock, note["held"])
            if (
                not outcome["supplemental"] and outcome["declined"]
                or outcome["audit"]["decisions"]
                != len(days[outcome["offset"]::outcome["interval"]])
                or any(not policy.SHA.fullmatch(outcome[k]) for k in (
                    "equity_sha256", "fills_sha256", "orders_sha256", "execution_sha256",
                    "holdings_sha256", "stock_actions",
                ))
            ):
                raise ValueError("unexpected Jinke entry, share change or accounting")
        key = original["offset"], original["supplemental"], original["stress"]
        economic = digest([note, journal._economic(outcome)])
        if twins.setdefault(key, economic) != economic:
            raise ValueError("20/60 daily entry paths differ")
    if _receipts(rows) != RECEIPTS:
        raise ValueError("different frozen Jinke rows, original interruptions, prefixes or lots")


def _report(original, days, source, proof, market, rows, batches):
    contract, targets = source
    binding = j.bind(proof, market)
    policy._batches(original, days, batches, True)
    with localcontext(Context(prec=256)) as ctx:
        ctx.traps[Inexact] = True
        _verify_rows(days, targets, rows, binding)
    failures = Counter(r["outcome"]["blocked"] for r in rows if "blocked" in r["outcome"])
    return dict(
        version=VERSION, plan=PLAN, source_version=entry.SOURCE, source_plan=entry.PLAN,
        source_sha256=SOURCE, rights_sha256=RIGHTS, contract_sha256=contract,
        **policy.FLAGS, automatic_promotion=False, calendar=list(map(str, days)),
        market=market, proof=deepcopy(proof), proof_sha256=j.NOTICE, evidence_sha256=binding,
        batches=batches, batches_sha256=digest(batches),
        prior_batches_sha256=digest(original["batches"]),
        targets_sha256=digest(targets), affected=len(rows), completed=len(rows)-failures.total(),
        blocked_reasons=dict(failures), rows_sha256=digest(rows), rows=rows,
    )


def recover(original, h, menus, *, proof, rights, progress=None):
    """Replay only 112 I accounts. Require live market controls on both sides of replay."""
    days = h.days[-venue.SAMPLE:]
    with localcontext(Context(prec=28)):
        source = _source(original, days)
        _declined(original, rights, days, source[1])
        market = market_proof(h)
        binding = j.bind(proof, market)
        live = rights_replay._live(original, h, days, menus, entry.Book)
        if live[1] != policy._offline(rights["rights"]):
            raise ValueError("live rights receipts differ from non-subscription scenario")
        rows, batches = _replay(h, days, menus, live[0], source[1], binding, progress)
        if (
            live != rights_replay._live(original, h, days, menus, entry.Book)
            or market != market_proof(h) or j.bind(proof, market) != binding
            or policy.archive._canonical(original) != SOURCE
            or policy.archive._canonical(rights) != RIGHTS
        ):
            raise ValueError("changed Jinke sources during replay")
    result = _report(original, days, source, proof, market, rows, batches)
    if policy.archive._canonical(result) != SEALED:
        raise ValueError("different regenerated 2202 Jinke archive")
    return result


def _checked(original, sidecar, proof):
    """Caller authenticates the compressed sidecar. Rebuild all internal checks offline."""
    if policy.archive._canonical(sidecar) != SEALED:
        raise ValueError("different frozen 2202 Jinke archive")
    days = [date.fromisoformat(d) for d in sidecar["calendar"]]
    source = _source(original, days)
    check = _report(
        original, days, source, proof, sidecar["market"], sidecar["rows"], sidecar["batches"],
    )
    if digest(check) != digest(sidecar):
        raise ValueError("changed Jinke receipt, counts or path digest")
    return days, source[1]


def _project(base, sidecar):
    """Change just the selected accounts and their continuous summaries in a copy."""
    before = _windows(base)
    result = deepcopy(base)
    current = result["continuous"]
    edits = {line["index"]: line for line in sidecar["rows"]}
    if len(edits) != sidecar["affected"]:
        raise ValueError("duplicate Jinke replacement")
    untouched = []
    for w, (old, new) in enumerate(zip(before, _windows(result), strict=True)):
        for i, (prior, row) in enumerate(zip(old["accounts"], new["accounts"], strict=True)):
            if not w and i in edits:
                change = edits.pop(i)
                if digest(change["original"]) != digest(prior) or prior["blocked"] != j.BLOCK:
                    raise ValueError("Jinke cohort changed or intersected subscription")
                new["accounts"][i] = deepcopy(change["outcome"])
            else:
                stamp = digest(prior)
                if stamp != digest(row) or row.get("blocked") == j.BLOCK:
                    raise ValueError("missing Jinke projection or different unaffected account")
                untouched.append((w, i, stamp))
    if edits or result.get("non_subscription") != base.get("non_subscription"):
        raise ValueError("unapplied Jinke outcomes or changed subscription receipt")
    summary = first.pairs.describe(current["accounts"], names=entry.NAMES)
    current.update({k: encoded(summary[k]) for k in ("groups", "blocks", "pairs")})
    result["jinke_settlement"] = dict(
        version=VERSION, plan=PLAN, source_sha256=SOURCE, rows_sha256=sidecar["rows_sha256"],
        evidence_sha256=sidecar["evidence_sha256"], affected=sidecar["affected"],
        completed=sidecar["completed"], unchanged=len(untouched),
        unchanged_sha256=digest(untouched),
        rights_sha256=RIGHTS if "non_subscription" in base else None,
    )
    report._contract(result)
    report._check_scenario(_windows(result), result.get("non_subscription"))
    return result


def apply(original, sidecar, *, proof, rights=None):
    """Build J or R+J. Both views require the original, never a pre-applied archive."""
    days, targets = _checked(original, sidecar, proof)
    base = original if rights is None else _declined(original, rights, days, targets)
    return _project(base, sidecar)


def _matched(grid, pair, interval, extra, stress, offsets):
    """Use the original signed-drawdown and Sharpe conventions on the stated subset."""
    values = [grid[s, interval, extra, stress] for s in pair]
    groups = [{i: (first.pairs._Success(
        v[i]["total"], v[i]["drawdown"], v[i]["sharpe"],
    ), None) for i in offsets} for v in values]
    layer = report.paired._layer(*groups, offsets, extra, stress, ())
    ratios = {(extra, stress, i): (values[0][i]["sharpe"], values[1][i]["sharpe"])
              for i in offsets}
    layer.update(report.paired._sharpe(layer, ratios))
    report._extend(layer, *values)
    keys = (
        "offsets", "paired", "sharpe_paired", "triple", "median_total_delta",
        "median_cagr_delta", "median_drawdown_delta", "median_sharpe_delta",
        "worst_drawdown", "baseline_worst_drawdown", "median_turnover_delta",
        "median_friction_delta", "median_exposure_delta",
    )
    return {k: layer[k] for k in keys}


def _comparisons(before, after):
    # Pair on the same starts at both costs within a settlement, as in compare_mixed_pairs.
    old, new = (report._index(r["continuous"], entry.NAMES) for r in (before, after))
    findings = []
    pairs = [
        (entry.policy.PRIMARY, NOW), (entry.policy.CONFIRM, NOW),
        (NOW, report.BASE), (NOW, "exit_daily"), (NOW, "exit_hold"),
    ]
    for pair, interval, extra in product(pairs, first.pairs.INTERVALS, first.pairs.FLAGS):
        prior, projected = ([
            i for i in first.pairs.OFFSETS
            if all(
                not isinstance(grid[arm, interval, extra, cost][i], str)
                for arm, cost in product(pair, first.pairs.FLAGS)
            )
        ] for grid in (old, new))
        added = sorted(set(projected) - set(prior))
        if not set(prior) <= set(projected) or not set(added) <= set(OFFSETS):
            raise ValueError("unexpected common offset change")
        for stress in first.pairs.FLAGS:
            args = pair, interval, extra, stress
            findings.append(dict(
                name=pair[0], baseline=pair[1], interval=interval, supplemental=extra,
                stress=stress, original=_matched(old, *args, prior),
                projected=_matched(new, *args, projected),
                recovered_only=_matched(new, *args, added),
            ))
    return findings


def audit(original, sidecar, *, proof, rights):
    """Offline before/after diagnostics. No gain is imputed to a missing original account."""
    days, targets = _checked(original, sidecar, proof)
    views = {}
    with localcontext(Context(prec=256)) as ctx:
        ctx.traps[Inexact] = True
        for label, base in (
            ("original", original),
            ("non_subscription", _declined(original, rights, days, targets)),
        ):
            view = _project(base, sidecar)
            views[label] = dict(
                **view["jinke_settlement"], non_subscription=base.get("non_subscription"),
                continuous=_comparisons(base, view),
            )
            del view
    return encoded(dict(
        version=VERSION, plan=PLAN, **policy.FLAGS, automatic_promotion=False, views=views,
        affected=sidecar["affected"], completed=sidecar["completed"],
        blocked_reasons=sidecar["blocked_reasons"],
    ))
