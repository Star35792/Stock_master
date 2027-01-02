"""Second execution pass with 48-session chunks, reconciled to the frozen unadjusted market."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal as D
from itertools import product

from app.backtest.cash_fees import money
from scripts.research import (
    liquidity_exit_attribution as allocation,
    liquidity_exit_check as check,
    liquidity_export as export,
)

source, sim, run, rules = check.source, check.sim, check.run, check.rules
attr, ev = allocation.attr, check.ev
WIDTH = 48


def reprice(market, obs, fee, dates):
    """Independently sweep one-share history; charge actual round-lot tariffs on both legs."""
    t = obs["trials"][fee]
    if t["status"] != "filled":
        return 0
    symbol, i = obs["symbol"], obs["i"]
    start = dates[i+1]
    asset, costs = run.venue.asset(symbol), sim.check.tariff(fee)
    px = market.bars[symbol, start][0]
    qty = t["quantity"]
    buy = costs.quote(asset, date.fromisoformat(start), "buy", px, qty)
    if px != D(t["price"]) or buy.total_cost != D(t["fee"]):
        raise ValueError("wrong purchase fill or fee")
    final = str(sim.check.deadline(date.fromisoformat(start)))
    amounts, count = {}, 0
    for out in t["outcomes"]:
        if out is None:
            continue
        age, cash = out
        if age in amounts and amounts[age] != D(cash):
            raise ValueError("same final open gave two net results")
        amounts[age] = D(cash)
        count += 1
    paid = taxable = D()
    for k in range(1, max(amounts, default=0)+1):
        close, sale = dates[i+k:i+k+2]
        for kind, dividend, shares in market.actions.get((symbol, close), ()):
            if close == start or kind not in ("cash_dividend", "mixed", "bonus_share"):
                raise ValueError("unsupported ex-date")
            paid += money(qty*dividend)
            taxable += qty*dividend
            qty += int(qty*shares)
        if k in amounts:
            if (sale > final or (symbol, sale) in market.halts
                    or market.actions.get((symbol, sale))):
                raise ValueError("nontradable or late sale")
            price = market.bars[symbol, sale][0]
            sell = costs.quote(asset, date.fromisoformat(sale), "sell", price, qty)
            pnl = paid-money(taxable*D(".20"))+sell.cash_change+buy.cash_change
            if pnl != amounts[k]:
                raise ValueError(f"wrong net at {symbol}, {start}, {sale}, {fee}")
    return count


def confirm_events(prepared, prefix, checksum):
    doc = check.events(prefix, checksum)
    rerun = ev.simulate(prepared, WIDTH)
    if (rerun["events_sha256"] != doc["events_sha256"]
            or rerun["counts"] != doc["counts"]):
        raise ValueError("opportunity re-execution differs")
    del rerun
    dates, tape = doc["dates"], prepared.tape
    groups, totals = {}, Counter()
    for row in doc["events"]:
        groups.setdefault(row["symbol"], []).append(row)
    names = sorted(groups)
    with sim.screen.connect(prepared.data) as con:
        for lo in range(0, len(names), 180):
            selected = names[lo:lo+180]
            market = attr.inputs(con, selected)
            if market.dates[-len(dates):] != dates:
                raise ValueError("different calendar on extension")
            for s in selected:
                for r in groups[s]:
                    signal = dates[r["i"]]
                    original = tape[date.fromisoformat(signal)]
                    reading = original.evidence[s]
                    attr.validate_entry(market, dict(symbol=s, signal=signal, evidence=reading))
                    if (r["industry"] != reading.industry or r["L"] != allocation.active(reading)
                            or r["ML"] != (s in {p.symbol for p in original.candidates("ML")})):
                        raise ValueError("changed entry evidence")
                    for fee in check.book.FEES:
                        totals[fee] += reprice(market, r, fee, dates)
            del market
    if sim.screen.sealed(prepared.data) != doc["source"]:
        raise ValueError("market changed during verification")
    print("reconciled events", len(names), totals, doc["events_sha256"], flush=True)
    return totals


def play(prepared, parent, doc):
    """Rebuild every continuous and reset account, retaining only strict L and arm traces."""
    days, funds = list(prepared.tape), prepared.bridge.funds
    live, batch_group, details = [], [], {}
    grid = product(rules.ANCHORS+rules.ARMS, run.OFFSETS, (False, True), check.book.FEES)
    for n, i, sup, f in grid:
        trace = not sup and (n == "L" or n in rules.ARMS)
        obj = rules.build(n, i, sup, f, funds, days, trace)
        live.append((f, obj, []))
        if trace:
            details[n, f, i] = obj

    def needed(lo):
        if lo % run.BLOCK == 0:
            batch_group[:] = live+list(rules.books(funds, days[lo:lo+run.BLOCK]))
        return {s for _, a, _ in batch_group for s in a.required()}

    for lo, chunk, batch in sim.batches(
        prepared.data, prepared.bridge, prepared.issuer, days, needed, WIDTH,
    ):
        for d in chunk:
            market, views = batch.day(d), rules.frames(prepared.tape[d])
            for _, obj, touched in batch_group:
                if obj.setup.name in rules.ANCHORS:
                    obj.step(market, views[obj.setup.name])
                else:
                    sim.step(obj, market, views, touched)
        if (lo+len(chunk)) % run.BLOCK == 0:
            j = lo//run.BLOCK+1
            span = days[(j-1)*run.BLOCK:j*run.BLOCK]
            window = sim.finish(
                batch_group[len(live):], span, rules, parent["accounts"][j],
            )
            if sim.encode(window) != sim.encode(doc["accounts"][j]):
                raise ValueError("reset account changed")
            print("verified reset", j, chunk[-1], flush=True)
    batch_group.clear()
    # The archive deliberately stores only a small representative trace. Compare all other
    # fields, all hashes and every retained trace, then reconstruct strict ledgers in memory.
    full = sim.finish(live, days, rules, parent["accounts"][0])
    for row in full["accounts"]:
        if row["offset"] or row["fee"] == "stress":
            row.pop("trace", None)
    if sim.encode(full) != sim.encode(doc["accounts"][0]):
        raise ValueError("continuous account changed")
    print("all paths verified", run.panel.digest(doc["accounts"]), flush=True)
    return details


def inspect(details, market, tape):
    comparisons, ages, portfolio, samples = {}, [], [], []
    summary = Counter()
    calendar = {}
    for f, i in product(check.book.FEES, run.OFFSETS):
        def row_for(n, fee=f, offset=i):
            return json.loads(sim.encode(details[n, fee, offset].record(fee)))

        baseline = row_for("L")
        if not check.p.valid(baseline):
            raise ValueError("incomplete L ledger")
        reference, rows = allocation.age_rows(market, tape, baseline)
        ages.extend(rows)
        previous = check.book.ledger.INITIAL
        changes = calendar.setdefault(f, Counter())
        for day, equity, *_ in baseline["trace"]["daily"]:
            changes[day] += D(equity)-previous
            previous = D(equity)
        summary["L", f] += len(reference)
        for name in rules.ARMS:
            candidate = row_for(name)
            if not check.p.valid(candidate):
                continue
            trades = allocation.validate(market, tape, candidate)
            summary[name, f] += len(trades)
            delta = D(candidate["final"])-D(baseline["final"])
            components = allocation.paired(trades, reference, delta)
            comparisons[name, f, i] = components
            portfolio.append((
                "是", attr.tables.SCENARIOS[f], i, f"{name} {rules.LABELS[name]}",
                *components.values(),
            ))
            if not i and f in ("F", "base"):
                for t in trades:
                    line = list(attr.line(("L", False, f, i), dict(t, reason="trend")))
                    line[3] = f"{name} {rules.LABELS[name]}"
                    line[11] = rules.REASONS[t["reason"]]
                    samples.append(line)
    for fee, values in calendar.items():
        if (len(values) != run.venue.SAMPLE or sum(values.values()) != sum(
            r[11] for r in ages if r[1] == attr.tables.SCENARIOS[fee]
        )):
            raise ValueError("unreconciled daily concentration")
    return dict(ages=ages, portfolio=portfolio, samples=samples, calendar=calendar,
                comparisons=comparisons, counts=summary)


def confirm_accounts(prepared, prefix, checksum):
    doc, periods, traces = check.accounts(prefix, checksum)
    parent = sim.original()[0]
    signature = source.header(prepared, rules, check.replay)
    if any(doc[k] != json.loads(sim.encode(v)) for k, v in signature.items()):
        raise ValueError("unexpected source header")
    details = play(prepared, parent, doc)
    symbols = sorted({t[2] for obj in details.values() for t in obj.fills})
    with sim.screen.connect(prepared.data) as con:
        market = attr.inputs(con, symbols)
        if (market.dates[-len(prepared.tape):] != list(map(str, prepared.tape))
                or export.coverage(con, list(prepared.tape))[2] != doc["factors"]["industry"]):
            raise ValueError("unverified calendar or industry")
    results = inspect(details, market, prepared.tape)
    count = sum(
        check.p.valid(periods[0][n, False, f, i])
        for n, f, i in product(rules.ARMS, check.book.FEES, run.OFFSETS)
    )
    if (len(results["samples"]) != sum(map(len, traces.values()))
            or len(results["portfolio"]) != count
            or signature != source.header(prepared, rules, check.replay)):
        raise ValueError("incomplete strict account reconciliation")
    print("reconciled accounts", len(details), results["counts"], flush=True)
    return results
