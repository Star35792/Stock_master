"""Measure the direct value of one confirmed exit, with the rest of the book frozen."""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
from decimal import Context, Decimal as D, localcontext
from hashlib import sha256
from statistics import median

from app.backtest.stock_scenario import UnsettledStockAction
from scripts.research import replay_pure_rights as rights, replay_pure_stock as base

PLAN = "20261228-1953-pure-exit-counterfactual"
VERSION = "pure_exit_counterfactual_v1"
BODY = "8fd6fe7869b1850861bb17370f001b3a69c52b933ab36ce29bf7df08311169d8"
NAME = "exit_break"
PRIMARY = 60
HORIZONS = (20, PRIMARY)
CASES = {
    ("supplemental" if extra else "strict")+("_stress" if stress else "_base"): (extra, stress)
    for extra, stress in base.report.SCENARIOS
}
FLAGS = dict(
    research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
    tradability_verified=False, survivorship_bias_resolved=False,
)
study, digest, encoded = base.study, base.digest, base.encoded


def _hash(original):
    # The caller may already have several archives open. Avoid a full text/bytes copy.
    encoder = json.JSONEncoder(
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    body = sha256()
    for part in encoder.iterencode(original):
        body.update(part.encode())
    return body.hexdigest()


def _source(original):
    if _hash(original) != BODY:
        raise ValueError("expected the sealed first-round personal-rate archive")
    base.report._contract(original)
    if (
        "non_subscription" in original or tuple(original["names"]) != base.NAMES
        or original["rules"]["panel_sha256"] != base.PANEL
        or original["version"] != base.report.SOURCE
    ):
        raise ValueError("different pure stock basis or derived account")
    cases = {flags: key for key, flags in CASES.items()}
    rows = {}
    for row in original["continuous"]["accounts"]:
        if row["name"] == NAME and row["interval"] == PRIMARY:
            key = row["offset"], cases[row["supplemental"], row["stress"]]
            if key in rows or "blocked" in row:
                raise ValueError("interrupted or duplicate original exit book")
            rows[key] = row
    if set(rows) != {(i, key) for i in study.pairs.OFFSETS for key in CASES}:
        raise ValueError("missing exit book")
    dates = [v[0] for v in rows[0, "strict_base"]["trace"]["daily"]]
    if (
        dates != sorted(set(dates)) or len(dates) != 1440
        or digest(dates) != original["continuous"]["calendar_sha256"]
    ):
        raise ValueError("different original calendar")
    return rows, dates


def _signals(row):
    """Only use information through the signal close, including any buy at that open."""
    journal = row["journal"]
    events, entries = journal["exits"], journal["entries"]
    same_day = Counter(v["signal"] for v in events)
    held, j = {}, 0
    for event in events:
        day, s = event["signal"], event["symbol"]
        while j < len(entries) and entries[j][1] <= day:
            if entries[j][2] in held:
                raise ValueError("unexpected purchase over prior position")
            held[entries[j][2]] = tuple(entries[j])
            j += 1
        if event["reason"] != "break" or s not in held:
            raise ValueError("missing acquisition or unexpected sell rule")
        entry = held.pop(s)
        yield (day, s), (entry, same_day[day] == 1)


def _schedule(rows, dates):
    pool = defaultdict(lambda: defaultdict(dict))
    raw, distinct = Counter(), defaultdict(set)
    for (offset, case), row in rows.items():
        for signal, info in _signals(row):
            if case in pool[signal][offset]:
                raise ValueError("duplicate dated signal")
            pool[signal][offset][case] = info
            raw[case] += 1
            distinct[case].add(signal)
    index, prior, events = {d: i for i, d in enumerate(dates)}, {}, []
    counts = Counter()
    for (day, s), offsets in sorted(pool.items()):
        common = {i: r for i, r in offsets.items() if r.keys() == CASES.keys()}
        matched = {
            i: r for i, r in common.items() if len({v[0] for v in r.values()}) == 1
        }
        single = [i for i, r in matched.items() if all(v[1] for v in r.values())]
        counts["same_offset"] += bool(common)
        counts["same_entry"] += bool(matched)
        counts["single_new_exit"] += bool(single)
        if not single:
            continue
        t = index[day]
        if s in prior and t <= prior[s]+PRIMARY:
            counts["overlap"] += 1
            continue
        prior[s] = t
        chosen = min(single)
        through = {
            str(n): dates[t+n] if t+n < len(dates) else None for n in HORIZONS
        }
        events.append(dict(
            signal=day, symbol=s, index=t, offset=chosen, matching_offsets=len(single),
            entry=list(matched[chosen]["strict_base"][0]), through=through,
        ))
    return dict(
        version=VERSION, plan=PLAN, source_sha256=BODY, **FLAGS, policy=NAME,
        primary=PRIMARY, horizons=list(HORIZONS), calendar_sha256=digest(dates),
        counts=dict(
            accounts=len(rows), signals=dict(raw), unique={k: len(v) for k, v in distinct.items()},
            union=len(pool), **counts, selected=len(events),
            mature={str(n): sum(bool(e["through"][str(n)]) for e in events) for n in HORIZONS},
        ),
        events=events, events_sha256=digest(events),
    )


def schedule(original):
    """Return the event population and exclusions, without loading market data."""
    return _schedule(*_source(original))


class _Branch(base.Book):
    """Continue the original ledger. Only an existing exit intent can generate orders."""

    def __init__(self, source, *, target=None):
        if (
            source.failure or source.plan is not None or source.stocks._open is not None
            or source.fund_cash or source.fund_mv or source.funds.receivable
            or source.setup.name != NAME or source.tariffs != base.orders.HUAXIN
        ):
            raise ValueError("expected a settled personal pure-stock close")
        self.__dict__.update(vars(source))
        # The streaming hash has no pickle protocol. Clone its state explicitly.
        journal = source.stocks._journal
        self.stocks = deepcopy(source.stocks, {id(journal): journal.copy()})
        # The ETF market reference tables are read-only. Payment/record state is private.
        shared = ("_days", "_records", "_events", "_symbols", "_blocked")
        refs = [getattr(source.funds, k) for k in shared]
        self.funds = deepcopy(source.funds, {id(obj): obj for obj in refs})
        self.holdings, self.prices = source.holdings.copy(), source.prices.copy()
        self.days, self.equity = source.days[-1:], source.equity[-1:]
        self.invested = source.invested[-1:]
        self.audit, self.fills, self.log, self.detail = Counter(), [], [], None
        self.fees = dict.fromkeys(source.fees, D())
        self.start_tax, self.start_dividend = self.stocks._tax, self.stocks._paid
        self.pending = tuple(o for o in source.pending if o.symbol == target)
        self.active = base.signals.Signals(NAME)
        if target is not None:
            event = deepcopy(source.active.live[target])
            if (
                event["signal"] != self.days[0] or event["reason"] != "break"
                or event["filled"] is not None or any(o.quantity >= 0 for o in self.pending)
            ):
                raise ValueError("not a fresh exit")
            self.active.live[target] = event
            self.active.events.append(event)

    def decision(self, market, candidates, equity):
        if not self.active.live:
            return None
        return {
            s: base.orders.Target(n, base.orders.SEAT)
            for s, n in self.holdings.items() if s not in self.active.live
        }

    def observe(self, expected):
        if self.failure:
            return dict(blocked=self.failure, completed=len(self.days)-1)
        if self.days != expected:
            raise ValueError("unmatched exit branch calendar")
        try:
            stock = self.stocks.summary()
        except UnsettledStockAction as exc:
            return dict(blocked=str(exc), completed=len(self.days)-1)
        fee, end = sum(self.fees.values(), D()), self.equity[-1]
        if (
            len(self.fills) > 1 or any(f[3] >= 0 for f in self.fills)
            or sum((f[6] for f in self.fills), D()) != fee
            or end != self.cash+self.stock_mv+stock["receivable"]
            or self.cash != study.ledger.INITIAL+self.stock_cash+stock["net_cash"]
            or self.fund_mv or self.fund_cash or self.funds.receivable
        ):
            raise ValueError("unreconciled frozen exit cash or execution")
        peak = self.equity[0]
        drawdown = D()
        for value in self.equity:
            peak = max(peak, value)
            drawdown = min(drawdown, (value-peak)/peak)
        return dict(
            end=end, net=(end-self.equity[0])/self.equity[0], drawdown=drawdown,
            fees=fee, tax=stock["tax_debited"]-self.start_tax,
            dividends=stock["cash_paid"]-self.start_dividend,
            pending_tax=stock["tax"]["pending_tax"], equity_sha256=digest(self.equity),
            stock_sha256=digest(stock), holdings_sha256=base.costs.holdings_sha256(self.holdings),
        )


class _Trial:
    def __init__(self, book, event):
        s = self.symbol = event["symbol"]
        self.actual = book.active.live[s]
        last = next(e for e in reversed(book.active.entries) if e[2] == s)
        if (
            encoded(last) != event["entry"] or book.setup.offset != event["offset"]
            or str(book.days[-1]) != event["signal"] or book.stocks.tax.positions != book.holdings
            or sum(e["signal"] == book.days[-1] for e in book.active.live.values()) != 1
        ):
            raise ValueError("different trigger, entry lot, tax state, or account")
        self.sell, self.keep = _Branch(book, target=s), _Branch(book)
        self.value = book.holdings[s]*book.prices[s]
        self.start = dict(
            equity=book.equity[-1], value=self.value, shares=book.holdings[s], price=book.prices[s],
            cash=book.cash, basis_sha256=digest([asdict(lot) for lot in book.stocks.tax.lots[s]]),
            holdings_sha256=base.costs.holdings_sha256(book.holdings),
        )

    def required(self):
        return self.sell.required() | self.keep.required()

    def step(self, market):
        self.sell.step(market, None)
        self.keep.step(market, None)
        if self.sell.failure or self.keep.failure:
            return

        def rest(b):
            return {s: n for s, n in b.holdings.items() if s != self.symbol}

        if (
            rest(self.sell) != rest(self.keep) or self.keep.log or self.keep.pending
            or any(r[2] != self.symbol or r[3] >= 0 for r in self.sell.log)
            or self.sell.active.events[0] != self.actual
        ):
            raise ValueError("different non-target holdings or original exit execution")

    def observe(self, days):
        a, b = self.sell.observe(days), self.keep.observe(days)
        signal = self.sell.active.events[0]
        outcome = dict(
            sale=a, hold=b, filled=signal["filled"], attempts=len(self.sell.log),
            rejected=len(self.sell.log)-len(self.sell.fills), deferred=len(signal["deferred"]),
            pending=bool(self.sell.active.live), exit_sha256=digest(signal),
            commissions=self.sell.fees["commission"], stamp=self.sell.fees["stamp_duty"],
        )
        if "blocked" in a or "blocked" in b:
            return outcome
        spread = [x-y for x, y in zip(self.sell.equity, self.keep.equity, strict=True)]
        if not self.sell.fills and any(spread):
            raise ValueError("no sale but different economic outcomes")
        cost = a["fees"]-b["fees"]+a["tax"]-b["tax"]
        return dict(
            outcome, direct=spread[-1]/self.value, gross=(spread[-1]+cost)/self.value,
            account=a["net"]-b["net"], drawdown=a["drawdown"]-b["drawdown"],
            avoided=max(spread)/self.value, foregone=-min(spread)/self.value,
            fee_delta=a["fees"]-b["fees"], tax_delta=a["tax"]-b["tax"],
        )


def _replay(h, menus, rows, plan, issuer, progress):
    books = {}
    for offset, case in rows:
        setup = study.ledger.Setup(NAME, PRIMARY, offset, *CASES[case])
        books[offset, case] = base.Book(
            setup, h.funds, trace=not offset and not setup.stress,
        )
    days, events = list(menus), plan["events"]
    entering, active, records = defaultdict(list), {}, []
    for j, e in enumerate(events):
        entering[e["index"]].append(j)
        records.append(dict(event_index=j, start={}, observations={}))
    batches, i = [], 0

    def required():
        symbols = set().union(*(book.required() for book in books.values()))
        for group in active.values():
            for trial in group.values():
                symbols.update(trial.required())
        return symbols

    for batch in study.venue.batches(
        h, required, start=days[0], distribution=issuer, extra_stocks=menus,
    ):
        batches.append(batch.proof)
        for day in batch.days:
            if i >= len(days) or day != days[i]:
                raise ValueError("different exit replay calendar")
            market = batch.day(day)
            options = {NAME: study._eligible(market, menus[day])}
            for book in books.values():
                book.step(market, options)
                if book.failure:
                    raise ValueError("original exit book failed before a scheduled observation")
            for j, group in list(active.items()):
                start = events[j]["index"]
                age = i-start
                for trial in group.values():
                    trial.step(market)
                if age in HORIZONS:
                    records[j]["observations"][str(age)] = {
                        k: v.observe(days[start:i+1]) for k, v in group.items()
                    }
                if age == PRIMARY:
                    del active[j]
            for j in entering.get(i, ()):
                event = events[j]
                group = {
                    k: _Trial(books[event["offset"], k], event) for k in CASES
                }
                active[j] = group
                records[j]["start"] = {k: v.start for k, v in group.items()}
            i += 1
        if progress:
            progress(i, batch.days[-1], len(active))
    if i != len(days) or any(events[j]["through"][str(PRIMARY)] for j in active):
        raise ValueError("incomplete exit calendar")
    checks = []
    for key, book in sorted(books.items()):
        row = encoded(book.outcome(days))
        if row != rows[key]:
            changed = [k for k in row.keys() | rows[key].keys() if row.get(k) != rows[key].get(k)]
            raise ValueError(f"changed original exit book {key}: {sorted(changed)}")
        checks.append((key, digest(row)))
    return records, batches, digest(checks)


def _mean(items):
    return sum(items, D())/len(items) if items else None


def _calendar_mean(rows, field, omit=None):
    daily = defaultdict(list)
    for event, record in rows:
        if event["symbol"] != omit:
            daily[event["signal"]].append(record[field])
    yearly = defaultdict(list)
    for stamp, values in daily.items():
        yearly[stamp[:4]].append(_mean(values))
    return {year: _mean(v) for year, v in yearly.items()}


def _metric(rows, field):
    values = [r[field] for _, r in rows]
    by_year = _calendar_mean(rows, field)
    report = dict(
        mean=_mean(by_year.values()), yearly=by_year, median=median(values) if values else None,
        positive=sum(x > 0 for x in values), negative=sum(x < 0 for x in values),
        equal=sum(x == 0 for x in values),
    )
    if field in ("direct", "drawdown"):
        excluded = {
            s: _mean(_calendar_mean(rows, field, s).values())
            for s in sorted({e["symbol"] for e, _ in rows})
        }
        report.update(
            leave_year={y: _mean([v for k, v in by_year.items() if k != y]) for y in by_year},
            leave_company=excluded,
        )
        if rows:
            e, record = min(rows, key=lambda item: item[1][field])
            report["worst"] = dict(
                signal=e["signal"], symbol=e["symbol"], offset=e["offset"], value=record[field],
            )
    return report


def _group(rows):
    return dict(
        events=len(rows), sales=sum(bool(r["filled"]) for _, r in rows),
        pending=sum(r["pending"] for _, r in rows),
        rejected_attempts=sum(r["rejected"] for _, r in rows),
        deferred=sum(r["deferred"] for _, r in rows),
        metrics={k: _metric(rows, k) for k in (
            "direct", "drawdown", "account", "gross", "fee_delta", "tax_delta",
            "avoided", "foregone",
        )},
    )


def _horizon(events, records, horizon):
    complete, interrupted = Counter(), Counter()
    common, mature = [], 0
    for j, (event, record) in enumerate(zip(events, records, strict=True)):
        pairs = record["observations"].get(str(horizon))
        if (
            record["event_index"] != j or record["start"].keys() != CASES.keys()
            or (pairs is None) != (event["through"][str(horizon)] is None)
        ):
            raise ValueError("unmatched exit horizon or right-censoring")
        if pairs is None:
            continue
        if pairs.keys() != CASES.keys():
            raise ValueError("missing exit cost or settlement")
        mature += 1
        for case, result in pairs.items():
            for leg in ("sale", "hold"):
                if "blocked" in result[leg]:
                    interrupted[case+"/"+leg+"/"+result[leg]["blocked"]] += 1
        for label in ("strict", "supplemental"):
            complete[label] += all(
                "direct" in p for k, p in pairs.items() if k.startswith(label+"_")
            )
        if all("direct" in v for v in pairs.values()):
            common.append((event, pairs))
    coverage = dict(
        planned=len(events), mature=mature, tail=len(events)-mature,
        complete_by_settlement=dict(complete), blocked_legs=dict(interrupted),
        common=len(common), offsets=dict(Counter(str(e["offset"]) for e, _ in common)),
        dates=dict(Counter(e["signal"] for e, _ in common)),
        companies=dict(Counter(e["symbol"] for e, _ in common)),
        signal_years=dict(Counter(e["signal"][:4] for e, _ in common)),
    )
    return dict(
        coverage=coverage,
        scenarios={k: _group([(e, pairs[k]) for e, pairs in common]) for k in CASES},
    )


def _status(primary):
    scenarios = primary["scenarios"].values()
    if len(primary["coverage"]["signal_years"]) < 3 or any(not s["sales"] for s in scenarios):
        return "insufficient_evidence"
    metrics = [s["metrics"][k] for s in scenarios for k in ("direct", "drawdown")]
    if any(m["mean"] <= 0 for m in metrics):
        return "no_joint_benefit"
    if any(
        v is None or v <= 0
        for m in metrics for key in ("leave_company", "leave_year") for v in m[key].values()
    ):
        return "unstable_benefit"
    return "positive_historical_exit_diagnostic_only"


def _market(h, menus, original):
    days = list(menus)
    issuer = study.distribution.load_distribution()
    if (
        h.days[-study.venue.SAMPLE:] != days or digest(h.proof) != digest(original["data"])
        or h.funds.sha256 != h.proof["funds"]
        or digest(rights._panel(days, h, menus)) != base.PANEL
        or issuer.sha256 != study.PRICE_PROOF
        or digest(asdict(issuer)) != digest(original["issuer"])
        or encoded([t.contract() for t in base.orders.HUAXIN]) != original["costs"]
        or original["book_version"] != study.ledger.VERSION
        or original["fill_version"] != base.orders.VERSION
    ):
        raise ValueError("changed exit market, personal fees, account or action evidence")
    return issuer


def diagnose(h, menus, original, *, progress=None):
    """Return bounded journal evidence and summaries, using one market pass and no writes."""
    study.verify_plan()
    rows, dates = _source(original)
    if dates != [str(d) for d in menus]:
        raise ValueError("unmatched source calendar")
    h.verify_derived()
    issuer = _market(h, menus, original)
    plan = _schedule(rows, dates)
    with localcontext(Context(prec=28)):
        records, batches, books = _replay(h, menus, rows, plan, issuer, progress)
        horizons = {str(n): _horizon(plan["events"], records, n) for n in HORIZONS}
    h.verify()
    if _market(h, menus, original) != issuer or _hash(original) != BODY:
        raise ValueError("exit source changed during replay")
    return encoded(dict(
        **plan, status=_status(horizons[str(PRIMARY)]), summary=horizons,
        records=records, records_sha256=digest(records), books_sha256=books,
        panel_sha256=base.PANEL, market_sha256=digest(h.proof), batches=batches,
        costs=original["costs"], issuer_sha256=issuer.sha256,
    ))
