"""Separate 480-session launch cohorts. Descriptive only; no switch selection or recovery."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal as D, localcontext
from statistics import mean, median

from scripts.research import replay_pure_peer as r

PLAN = "20261228-2222-pure-stock-peer-staggered"
VERSION = "pure_peer_staggered_v1"
B, H, DIRECT = ARMS = ("inc_stocks", r.HOLD, r.policy.DIRECT)
PAIRS = ((H, B), (DIRECT, H), (DIRECT, B))
LAYERS = tuple(r._name(*case) for case in r.LAYERS)
TRIPLE = ("total", "drawdown", "sharpe")
FIELDS = (*TRIPLE, "cagr", "exposure", "turnover", "friction", "tax", "trades", "stock_gross")
INITIAL = r.study.ledger.INITIAL
digest, encoded = r.digest, r.encoded


def _initial(book):
    if not book.fills:
        return None
    day = book.fills[0][1]
    basket = {}
    for _, d, s, n, _, price, cost, change, *_ in book.fills:
        if d != day:
            break
        if s in basket or n <= 0 or change >= 0 or price*n+cost != -change:
            raise ValueError("bad initial auction, stock or debit")
        basket[s] = dict(
            quantity=n, price=price, cost=cost, debit=-change, weight=-change/INITIAL,
        )
    debit = sum(x["debit"] for x in basket.values())
    if debit > INITIAL:
        raise ValueError("overfunded first auction")
    return dict(day=day, basket=basket, weight=debit/INITIAL)


def _full(book):
    equity = book.equity[-1]
    return dict(
        day=book.days[-1],
        basket={s: dict(quantity=n, price=book.prices[s], weight=n*book.prices[s]/equity)
                for s, n in sorted(book.holdings.items())},
        weight=book.invested[-1]/equity,
    )


def _switches(book):
    result = []
    for event in book.active.events:
        offer = event["evidence"]
        sale, buy = event.get("sale"), event.get("replacement")
        if not book.failure and bool(event["filled"]) != bool(sale and buy):
            raise ValueError("unexplained staggered peer substitution")
        result.append(dict(
            signal=event["signal"], old=event["symbol"], new=offer["candidate"],
            industry=offer["industry"], attempts=len(event["orders"]),
            sold=sale and sale["day"], tax=sale and sale.get("tax"),
            status=buy["status"] if buy else "unresolved", fallback=event.get("fallback"),
            event_sha256=digest(event),
        ))
    return result


def _row(book, days, first_full):
    row = book.outcome(days)
    summary = dict(
        first=_initial(book), full=first_full, outcome_sha256=digest(row),
        switches=_switches(book) if book.setup.name == DIRECT else [],
        closes=len(book.days), path_sha256=digest(book.equity),
        executions_sha256=digest(book.fills), orders_sha256=digest(book.log),
    )
    if "blocked" in row:
        return dict(**summary, blocked=row["blocked"])
    r.base.report._values(row, (days[-1]-days[0]).days)
    if (
        row["pending"] or row["observations"] != len(days)
        or not book.setup.supplemental and row["declined"]
        or book.setup.name != B and book.audit["signal_closes"] != len(days)-1
        or row["equity_sha256"] != summary["path_sha256"]
    ):
        raise ValueError("changed staggered settlement or clock")
    return dict(
        **summary, **{k: row[k] for k in FIELDS}, fees=row["fees"], final=row["final"],
        peak=row["peak_date"], trough=row["trough_date"], holdings_sha256=row["holdings_sha256"],
        pending_tax=row["pending_tax"], actions_sha256=row["stock_actions"],
        original_declined_rights=row["declined"],
    )


def _same_before_signal(h, d, day):
    events = d.active.events
    if events and events[0]["signal"] < day:
        return
    if (
        h.failure != d.failure or h.holdings != d.holdings or h.prices != d.prices
        or h.cash != d.cash or h.fills != d.fills or h.log != d.log
        or h.equity[-1:] != d.equity[-1:] or not events and h.pending != d.pending
    ):
        raise ValueError("D diverged from H before its first close signal")


class _Launch:
    """Rerun the exact coverage cohort alongside the new B and D books."""

    def __init__(self, funds, days, start):
        self.h = r._Cohort(funds, days, start, 0, continuous=False)
        self.days = self.h.days
        self.books, self.full = {}, {}
        for label, case, probe in zip(LAYERS, r.LAYERS, self.h.probes, strict=True):
            self.books[label] = {
                name: probe.book if name == H else
                r.Book(r.study.ledger.Setup(name, 60, 0, *case), funds)
                for name in ARMS
            }

    def required(self):
        return set().union(*(b.required() for group in self.books.values() for b in group.values()))

    def step(self, market, menu):
        self.h.step(market, menu)
        for label, group in self.books.items():
            for name, book in group.items():
                if name != H:
                    if market.day == self.days[-1]:
                        r._terminal(book, market)
                    else:
                        book.step(market, {name: menu})
                key = label, name
                if not book.failure and key not in self.full and len(book.holdings) == 8:
                    self.full[key] = _full(book)
            _same_before_signal(group[H], group[DIRECT], market.day)

    def result(self, scope):
        start = self.h.start
        if digest(self.h.proof({})) != digest(scope["cohorts"][20+start//60]):
            raise ValueError("staggered H coverage changed")
        for name, seen in self.h.common.items():
            events = [
                x for x in scope["events"][name] if tuple(x["cohort"]) == self.h.label
            ]
            if digest(list(seen.values())) != digest(events):
                raise ValueError("staggered peer opportunities changed")
        return dict(
            offset=start, start=str(self.days[0]), end=str(self.days[-1]),
            layers={label: {
                name: _row(book, self.days, self.full.get((label, name)))
                for name, book in group.items()
            } for label, group in self.books.items()},
        )


def _values(items):
    valid = [x for x in items if x is not None]
    return dict(
        n=len(valid), mean=mean(valid) if valid else None,
        median=median(valid) if valid else None, positive=sum(x > 0 for x in valid),
    )


def _diff(a, b):
    values = {
        k: None if a[k] is None or b[k] is None else D(a[k])-D(b[k]) for k in FIELDS
    }
    values["before_cost_and_tax"] = (
        D(a["final"])-D(b["final"])+values["friction"]+values["tax"]
    )/INITIAL
    return values


def _all(difference):
    return all(difference[k] is not None and difference[k] > 0 for k in TRIPLE)


def _worst(values):
    if not values:
        return None
    offset = min(values, key=values.get)
    return dict(offset=offset, value=values[offset])


def _aggregate(records):
    return dict(
        n=len(records), offsets=sorted(records),
        triple=sum(_all(d) for d in records.values()),
        worst_net_delta=_worst({i: d["total"] for i, d in records.items()}),
        metrics={
            k: _values([d[k] for d in records.values()]) for k in (*FIELDS, "before_cost_and_tax")
        },
    )


def _comparison(rows, a, b, years, common):
    matched = {
        i: _diff(row[a], row[b]) for i, row in rows.items()
        if "blocked" not in row[a] and "blocked" not in row[b]
    }
    aligned = {i: matched[i] for i in common}
    grouped = {
        y: _aggregate({i: v for i, v in aligned.items() if years[i] == y})
        for y in sorted(set(years.values()))
    }

    def equal(omitted=None):
        return {
            k: _values([g["metrics"][k]["mean"] for y, g in grouped.items() if y != omitted])
            for k in TRIPLE
        }

    return dict(
        matched=_aggregate(matched), common=_aggregate(aligned), years=grouped,
        equal_years=equal(), leave_one_year_out={y: equal(y) for y in grouped},
        common_three_better=[i for i, v in aligned.items() if _all(v)],
        matched_worst_drawdown={
            name: _worst({i: D(rows[i][name]["drawdown"]) for i in matched}) for name in (a, b)
        },
    )


def _baskets(rows, key, reference):
    sets, weights, count, overlap = defaultdict(list), set(), Counter(), {}
    max_weight = {}
    for i, row in rows.items():
        if (point := row[key]) is None:
            continue
        basket = point["basket"]
        symbols = tuple(sorted(basket))
        sets[symbols].append(i)
        weights.add(tuple((s, D(basket[s]["weight"])) for s in symbols))
        count.update(symbols)
        for s, v in basket.items():
            max_weight[s] = max(max_weight.get(s, D()), D(v["weight"]))
        if reference is not None:
            overlap[i] = len(basket.keys() & reference["basket"].keys())
    return dict(
        observed=sum(map(len, sets.values())), unique_sets=len(sets), unique_weights=len(weights),
        repeated_sets=[dict(symbols=s, offsets=v) for s, v in sets.items() if len(v) > 1],
        stocks=dict(count.most_common()), max_weight=max_weight, shared_with_first_h=overlap,
    )


def _arm(rows, reference):
    complete = {i: v for i, v in rows.items() if "blocked" not in v}
    triggered = [x for v in complete.values() for x in v["switches"]]
    return dict(
        complete=len(complete),
        blocked={i: v["blocked"] for i, v in rows.items() if "blocked" in v},
        original_declined_rights={
            i: v["original_declined_rights"] for i, v in complete.items()
            if v["original_declined_rights"]
        },
        worst_drawdown=_worst({i: D(v["drawdown"]) for i, v in complete.items()}),
        worst_total=_worst({i: D(v["total"]) for i, v in complete.items()}),
        initial={key: _baskets(rows, key, reference[key]) for key in ("first", "full")},
        exits=dict(
            complete_signals=len(triggered), sales=sum(bool(x["sold"]) for x in triggered),
            substitutions=dict(Counter(x["status"] for x in triggered)),
            fallback=sum(x["fallback"] is not None for x in triggered),
            companies=sorted({x["old"] for x in triggered}),
            blocked_signals=sum(len(v["switches"]) for v in rows.values() if "blocked" in v),
        ),
    )


def _summary(accounts):
    years = {v["offset"]: int(v["start"][:4]) for v in accounts}
    common = [
        v["offset"] for v in accounts if all(
            "blocked" not in row for group in v["layers"].values() for row in group.values()
        )
    ]
    summaries = {}
    for layer in LAYERS:
        rows = {v["offset"]: v["layers"][layer] for v in accounts}
        summaries[layer] = dict(
            arms={s: _arm({i: v[s] for i, v in rows.items()}, rows[0][H]) for s in ARMS},
            pairs={a+"-"+b: _comparison(rows, a, b, years, common) for a, b in PAIRS},
        )
    return dict(
        planned=len(accounts), common=common, year_counts=dict(Counter(years.values())),
        layers=summaries, four_layer_triple={
            a+"-"+b: sorted(set.intersection(*(
                set(v["pairs"][a+"-"+b]["common_three_better"]) for v in summaries.values()
            ))) for a, b in PAIRS
        },
    )


def _launches(h, menus, days, distribution, original, scope, progress):
    launches = [_Launch(h.funds, days, start) for start in r.STARTS]
    pos, batches = 0, []

    def active():
        return [g for g in launches if g.h.start <= pos < g.h.start+r.LENGTH]

    def required():
        return set().union(*(g.required() for g in active()))

    for batch in r.study.venue.batches(
        h, required, start=days[0], distribution=distribution, extra_stocks=menus,
    ):
        if not batch.days or batch.days != days[pos:pos+len(batch.days)]:
            raise ValueError("changed staggered calendar")
        batches.append(batch.proof)
        for d in batch.days:
            market = batch.day(d)
            menu = r.study._eligible(market, menus[d])
            for launch in active():
                launch.step(market, menu)
            pos += 1
        if progress:
            progress(pos, batch.days[-1], sum(
                bool(b.failure)
                for g in launches for group in g.books.values() for b in group.values()
            ))
    if pos != len(days) or pos != r.STARTS[-1]+r.LENGTH:
        raise ValueError("incomplete staggered sample")
    r.rights.policy._batches(original, days, encoded(batches), True)
    accounts = [g.result(scope) for g in launches]
    return dict(
        version=VERSION, plan=PLAN, peer_plan=r.PLAN, source_sha256=r.BODY,
        scope_sha256=r.SCOPE, panel_sha256=r.base.PANEL, **r.rights.policy.FLAGS,
        diagnostic_only=True, automatic_promotion=False, calendar_sha256=digest(days),
        added_non_subscription=False, original_settlement_layers=LAYERS,
        batches_sha256=digest(batches), arms=ARMS, interval=60, starts=r.STARTS,
        sessions=r.LENGTH, capital=INITIAL, tariff="huaxin", costs=original["costs"],
        rules_sha256=digest(r.rules(original["rules"])), source_version=r.SOURCE,
        book_version=original["book_version"], fill_version=original["fill_version"],
        market_sha256=digest(original["data"]), issuer_sha256=digest(original["issuer"]),
        accounts=accounts, accounts_sha256=digest(accounts), summary=_summary(accounts),
    )


def personal(h, menus, original, scope, *, progress=None):
    """Invoke with the same read lock as coverage; never infer unsupported rights."""
    with localcontext(Context(prec=28)):
        r._check_scope(scope)
        days = h.days[-r.study.venue.SAMPLE:]
        live = r._authenticated(original, h, days, menus)
        result = _launches(h, menus, days, live[0], original, scope, progress)
        if live != r._authenticated(original, h, days, menus):
            raise ValueError("changed staggered market evidence")
        r._check_scope(scope)
        return encoded(result)


def _weights(row, days, stress):
    first, full = row["first"], row["full"]
    if first is None:
        if full is not None or row.get("trades", 0):
            raise ValueError("missing initial auction")
        return
    start = date.fromisoformat(first["day"])
    if not 1 <= len(first["basket"]) <= 8 or start not in days[1:]:
        raise ValueError("invalid first investment date or basket")
    debit = D()
    for s, item in first["basket"].items():
        n = item["quantity"]
        if type(n) is not int or n <= 0 or n % r.policy.orders.LOT:
            raise ValueError("invalid initial size")
        q = r.policy.orders.quote(
            stress, s, start, "buy", D(item["price"]), n, tariffs=r.policy.orders.HUAXIN,
        )
        if (
            q.total_cost != D(item["cost"]) or -q.cash_change != D(item["debit"])
            or -q.cash_change/INITIAL != D(item["weight"])
        ):
            raise ValueError("initial outlay or personal tariff changed")
        debit -= q.cash_change
    if debit > INITIAL or D(first["weight"]) != debit/INITIAL:
        raise ValueError("initial aggregate outlay changed")
    if full is not None:
        end = date.fromisoformat(full["day"])
        items = list(full["basket"].values())
        weight = D(full["weight"])
        if (
            end not in days[1:] or end < start or len(items) != 8 or not 0 < weight <= 1
            or any(
                type(v["quantity"]) is not int or v["quantity"] <= 0
                or D(v["price"]) <= 0 or D(v["weight"]) <= 0 for v in items
            )
        ):
            raise ValueError("invalid full basket")
        values = [v["quantity"]*D(v["price"]) for v in items]
        invested = sum(values)
        # Eight rounded account weights; the stored summary omits the full daily equity path.
        if any(
            abs(value/invested*weight-D(item["weight"])) > D("1e-26")
            for value, item in zip(values, items, strict=True)
        ):
            raise ValueError("inconsistent marked weights")


def _check_launch(record, days, proof):
    if (
        record["start"] != proof["start"] or record["start"] != str(days[0])
        or record["end"] != str(days[-1]) or set(record["layers"]) != set(LAYERS)
    ):
        raise ValueError("unmatched launch dates or settlement layers")
    for layer, group in record["layers"].items():
        observed = proof["layers"][layer]
        if (
            set(group) != set(ARMS) or group[H].get("blocked") != observed["blocked"]
            or group[H]["closes"] != observed["closes"]
            or group[H]["first"] != group[DIRECT]["first"]
            or group[H]["full"] != group[DIRECT]["full"]
        ):
            raise ValueError("different H reference, D initial holdings or cohort")
        for name, row in group.items():
            _weights(row, days, layer.endswith("_stress"))
            if name != DIRECT and row["switches"]:
                raise ValueError("switches on a control account")
            if "blocked" in row:
                if not 0 <= row["closes"] <= len(days) or row.keys() & {*FIELDS, "final", "fees"}:
                    raise ValueError("truncated staggered account with results")
                continue
            final = D(row["final"])
            annual = (final/INITIAL)**(D("365.25")/(days[-1]-days[0]).days)-1
            if (
                row["closes"] != len(days) or D(row["total"]) != final/INITIAL-1
                or D(row["cagr"]) != annual or not -1 < D(row["drawdown"]) <= 0
                or sum(map(D, row["fees"].values())) != D(row["friction"])
                or layer.startswith("strict") and row["original_declined_rights"]
            ):
                raise ValueError("different settlement, costs or return arithmetic")


def verify(result, menus, original, scope, *, body):
    """Require the externally authenticated body; do not trust an internal digest alone."""
    with localcontext(Context(prec=28)):
        r._check_scope(scope)
        days = list(menus)
        if (
            r.base.archives._canonical(result) != body
            or r.base.archives._canonical(original) != r.BODY
            or result["version"] != VERSION or result["plan"] != PLAN
            or result["scope_sha256"] != r.SCOPE or result["source_sha256"] != r.BODY
            or result["rules_sha256"] != digest(r.rules(original["rules"]))
            or result["calendar_sha256"] != digest(days) or digest(days) != scope["calendar_sha256"]
            or result["sessions"] != r.LENGTH or tuple(result["starts"]) != r.STARTS
            or result["added_non_subscription"] is not False
            or result["diagnostic_only"] is not True
            or result["automatic_promotion"] is not False or result["costs"] != original["costs"]
            or result["accounts_sha256"] != digest(result["accounts"])
        ):
            raise ValueError("different authenticated staggered result or assumptions")
        for start, item, proof in zip(
            r.STARTS, result["accounts"], scope["cohorts"][20:], strict=True,
        ):
            if item["offset"] != start:
                raise ValueError("different staggered start")
            _check_launch(item, days[start:start+r.LENGTH], proof)
        summary = encoded(_summary(result["accounts"]))
        if digest(summary) != digest(result["summary"]):
            raise ValueError("different staggered paired or annual summary")
        return summary
