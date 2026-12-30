"""Re-batch fills, marks and distributions for the distinct continuous candidate paths."""

import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal as D, localcontext
from itertools import product
from pathlib import Path
from statistics import median

from scripts.research import liquidity_export as report

sim, p, ex = report.sim, report.p, report.ex
run, attr, verify = sim.run, report.attr, report.verify


def replay(data, prepared, names, source):
    tape, factors, bridge, issuer = prepared
    accounts = {}
    for name, fee, i in product(names, sim.book.FEES, run.OFFSETS):
        k = name, False, fee, i
        if (not p.valid(source[k]) or any(
            source[k][field] != source[name, True, fee, i][field]
            for field in ("equity_sha256", "orders_sha256", "fills_sha256", "exits")
        )):
            raise ValueError("different or incomplete paths require separate investigation")
        setup = sim.book.ledger.Setup(name, sim.book.INTERVAL, i, False, fee == "stress")
        model = sim.book.NoImpact if fee == "F" else sim.book.Account
        accounts[k] = model(setup, bridge.funds, list(tape), trace=True), []

    def required(_lo):
        return {s for a, _ in accounts.values() for s in a.required()}

    for lo, ds, batch in sim.batches(data, bridge, issuer, list(tape), required, 48):
        for d in ds:
            market = batch.day(d)
            for a, touches in accounts.values():
                sim.step(a, market, tape[d], touches)
        if (lo+len(ds)) % run.BLOCK == 0:
            print("rechecked", ds[-1], flush=True)
    symbols = sorted({r[2] for a, _ in accounts.values() for r in a.fills})
    with sim.screen.connect(data) as con:
        market = attr.inputs(con, symbols)
        if report.coverage(con, list(tape))[2] != factors["industry"]:
            raise ValueError("classification drift")
    return accounts, market, tape


def reconcile(key, account, touches, source, market, design, tape):
    name, _, fee, _ = key
    row = json.loads(sim.encode(account.record(fee)))
    if (not p.valid(row) or any(source[k] != row[k] for k in (
        "orders_sha256", "fills_sha256", "equity_sha256", "stock_actions", "exits", "audit",
    )) or json.loads(sim.encode(touches)) != source["broker_exposures"]):
        raise ValueError(f"changed account {key}")
    blocks = sim.prior.signed_blocks(account.equity)
    if blocks != list(map(D, source["blocks"])):
        raise ValueError("continuous profit attribution mismatch")
    events = verify.traces_of(row, design)
    mode = ("B" if name in ("BN", "MN") else "L") if design is ex else design.mode(name)
    trades = attr.audit(market, dict(p.annotate(row), name=mode), events)
    sectors, counts, exits, assets = Counter(), Counter(), Counter(), Counter()
    for t in trades:
        s, sector, pnl = t["symbol"], t["evidence"][0], t["net"]
        day = date.fromisoformat(t["signal"])
        frame = tape[day][name]
        if frame.day != day or s not in {v.symbol for v in frame.queue}:
            raise ValueError("not selected on that close")
        if design is not ex:
            design.validate_trade(t, market, name)
        counts[sector] += 1
        sectors[sector] += pnl
        assets[s] += pnl
        exits[t["reason"]] += pnl
    if sum(blocks) != sum(sectors.values(), D()) or sum(blocks) != sum(assets.values(), D()):
        raise ValueError("unexplained profit")
    return dict(
        blocks=blocks, sectors=sectors, counts=counts, exits=exits, symbols=assets,
        n=len(trades), positive=sum(t["net"] > 0 for t in trades),
        rejects=len(row["trace"]["rejected"]), sessions=len(account.equity),
    )


def describe(group):
    """Fixed-path attributions use sums or mean yuan. Never add medians."""
    if len(group) != len(run.OFFSETS):
        raise ValueError("incomplete attribution group")
    n = D(len(group))

    def aggregate(field):
        total = Counter()
        for rec in group:
            total.update(rec[field])
        return total

    sectors, counts, assets = (aggregate(k) for k in ("sectors", "counts", "symbols"))
    pieces = [sum(z)/n for z in zip(*(r["blocks"] for r in group), strict=True)]
    other = [sum(r["blocks"])-r["blocks"][3] for r in group]
    profit = sum(pieces)
    if abs(profit-sum(sectors.values())/n) > D(".0001"):
        raise ValueError("unreconciled period and sector totals")
    return dict(
        profit=profit, blocks=pieces, ex4=median(other), positive_ex4=sum(v > 0 for v in other),
        sectors=len(sectors), brokers=sectors[ex.SECTOR]/n, broker_trips=counts[ex.SECTOR],
        top=[(s, counts[s], g/n) for s, g in sectors.most_common(3)],
        worst=[(s, counts[s], g/n) for s, g in sectors.most_common()[:-4:-1]],
        largest=counts.most_common(1), tickers=len(assets),
        winners=[(s, g/n) for s, g in assets.most_common(3)],
        exits={s: v/n for s, v in aggregate("exits").items()},
        **{k: sum(r[k] for r in group) for k in ("n", "positive", "rejects", "sessions")},
    )


def summarize(data, prepared, checksum, doc, source, design):
    if sim.encode(prepared[1]) != sim.encode(doc["factors"]):
        raise ValueError("registered panel drift")
    groups = defaultdict(list)
    # Bound peak memory of full order, position and cash traces. Group boundaries are
    # independent of both signal and execution batching.
    for lo in range(0, len(design.ARMS), 6):
        names = design.ARMS[lo:lo+6]
        accounts, market, tape = replay(data, prepared, names, source)
        while accounts:
            k, (a, touches) = accounts.popitem()
            row = reconcile(k, a, touches, source[k], market, design, tape)
            groups[k[0]+"/"+k[2]].append(row)
        del market
        print("verified", names, flush=True)
    summaries = {k: describe(v) for k, v in sorted(groups.items())}
    if (len(summaries) != len(design.ARMS)*len(sim.book.FEES)
            or sim.screen.sealed(data) != doc["source"] or sim.registration(design)["code"]
            != doc["code"]):
        raise ValueError("incomplete audit or different market")
    return dict(
        research_only=True, exploratory=True, accounts=checksum,
        proof=ex.digest(summaries), results=summaries,
    )


def sectors_only(prepared):
    """Both original queues are identical inputs to both experiments. Rebuild LV and MN."""
    full, facts, bridge, issuer = prepared
    evidence = {k: facts[k] for k in ("signals", "census", "industry", "universe", "calendar")}
    tape, counts, chosen = {}, Counter(), []
    for d, frames in full.items():
        broad, narrow = (frames[n] for n in ("B", "BN"))
        old = ex.panel.Close(d, broad.queue, broad.evidence, broad.trend)
        new = ex.panel.Close(d, narrow.queue, narrow.evidence, narrow.trend)
        daily = ex.select(old, new, ())
        counts.update(ex.breadth(daily, tuple(daily)))
        chosen.append((d, {k: f.queue for k, f in daily.items()}))
        tape[d] = daily
    evidence.update(breadth=counts, queues=ex.digest(chosen))
    return tape, evidence, bridge, issuer


def inspect(path, checksum, design=ex, *, both=False):
    """Fix the registered feature width. Audit 96 vs 120 separately in liquidity_boundaries."""
    data = Path("data").resolve(strict=True)
    original = sim.original()[0]
    if sim.screen.sealed(data) != original["source"] or (both and design is ex):
        raise ValueError("changed inputs or missing factor study")
    with localcontext(Context(prec=28)):
        builder = sim.inputs if design is ex else design.inputs
        prepared = builder(data, design, original, width=sim.screen.BLOCK)
        if both:
            archive, signature = design.REFERENCE
            prior_doc, prior_rows, _ = verify.load(run.FOLDER / archive, signature, ex)
            earlier = summarize(
                data, sectors_only(prepared), signature, prior_doc, prior_rows[0], ex,
            )
            print("EXCLUSION", json.dumps(earlier, default=str, ensure_ascii=False), flush=True)
            del prior_doc, prior_rows
        doc, periods, _ = verify.load(path, checksum, design)
        return summarize(data, prepared, checksum, doc, periods[0], design)
