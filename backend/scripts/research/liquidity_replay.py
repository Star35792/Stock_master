"""Registered long-only studies on the frozen short-term market. Reuse the verified cash book."""

import argparse
import gzip
import json
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Context, localcontext
from hashlib import sha256
from itertools import product
from pathlib import Path

from scripts.research import (
    liquidity_exclusion as ex,
    short_signal_check as check,
    short_signal_recheck as prior,
)

run, pairs = check.run, check.pairs
book, screen = run.book, run.screen
ORIGINAL = (
    "20261229-2236-short-signal-accounts.json.gz",
    "de2d67db6e036592d039d001095441802a391f6ee7f51e3bd7427635294c67ea",
)
BASE = run.FOLDER / ORIGINAL[0]
VERSION = "liquidity_v1"


def original():
    return check.load(BASE, ORIGINAL[1])


def sha(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def registration(design):
    path = run.ROOT / "aiDoc" / "research" / design.PLAN
    if sha(path) != design.PLAN_SHA:
        raise ValueError("changed registration")
    files = {Path(m.__file__) for m in (ex, check, pairs, prior, design)} | {Path(__file__)}
    return dict(plan=design.PLAN_SHA, code=run.identity() | {p.name: sha(p) for p in files})


def inputs(data, design, receipt, *, width=screen.BLOCK):
    with ThreadPoolExecutor(max_workers=1) as workers:
        market = workers.submit(run.study.load_market)
        tape, facts = ex.build(
            data, receipt["factors"], with_full=design is ex, choose=design.select, width=width,
        )
        funds = market.result()
    issuer = run.study.distribution.load_distribution()
    if (funds.evidence_sha256 != receipt["fund_receipts"]
            or issuer.sha256 != receipt["issuer"] or list(funds.days[-len(tape):]) != list(tape)):
        raise ValueError("changed distribution or calendar")
    candidates = {}
    for d, frames in tape.items():
        if tuple(frames) != design.ANCHORS+design.ARMS or any(d != f.day for f in frames.values()):
            raise ValueError("incorrect path order or day")
        candidates[d] = (sorted({
            (p.symbol, p.industry) for frame in frames.values() for p in frame.queue
        }),)
    bridge = run.ExecutionTape(candidates, funds, run.venue.fund.bands(funds))
    return tape, facts, bridge, issuer


def books(names, funds, days, trace_names):
    for name, offset, sup, fee in product(names, run.OFFSETS, (False, True), book.FEES):
        cfg = book.ledger.Setup(name, book.INTERVAL, offset, sup, fee == "stress")
        trace = name in trace_names and not sup and offset == 0 and fee != "stress"
        cls = book.NoImpact if fee == "F" else book.Account
        yield fee, cls(cfg, funds, days, trace=trace), []


def step(account, market, frames, exposures):
    if account.failure:
        return
    name, first = account.setup.name, len(account.fills)
    account.step(market, frames[name])
    if name in ex.ANCHORS:
        return
    # Detect a reclassification even if the position is sold at this open.
    touched = account.holdings.keys() | {r[2] for r in account.fills[first:]}
    for s in sorted(touched):
        if market.industry(s) == ex.SECTOR:
            exposures.append((market.day, s))


def key(r):
    return r["name"], r["supplemental"], r["fee"], r["offset"]


def encode(value):
    return json.dumps(
        value, default=str, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        sort_keys=True,
    ).encode()


def comparable(r):
    return {k: v for k, v in r.items() if k not in ("trace", "blocks", "broker_exposures")}


def finish(active, days, design, anchor):
    """Re-run every anchor, compare all ledger fields and retain one copy of each path."""
    meta = dict(start=days[0], end=days[-1], sessions=len(days), calendar_sha256=ex.digest(days))
    if any(str(meta[k]) != str(anchor[k]) for k in run.legacy.CALENDAR):
        raise ValueError("unpaired reference calendar")
    controls = {key(r): comparable(r) for r in anchor["accounts"] if r["name"] in design.ANCHORS}
    matched, rows = {}, []
    for fee, account, exposures in active:
        row = account.record(fee)
        if row["name"] in design.ANCHORS:
            ref = controls[key(row)]
            if encode(comparable(row)) != encode(ref) or exposures:
                raise ValueError(f"reference drift {key(row)}")
            matched[key(row)] = ref
            continue
        row["broker_exposures"] = exposures
        if pairs.valid(row):
            row["blocks"] = prior.signed_blocks(account.equity)
        rows.append(row)
    if (len(matched) != len(design.ANCHORS)*120 or set(matched) != set(controls)
            or len(rows) != len(design.ARMS)*120):
        raise ValueError("incomplete account grid")
    return dict(
        **meta, accounts=rows, matched=len(matched),
        anchors_sha256=ex.digest([matched[k] for k in sorted(matched)]),
    )


def batches(data, bridge, issuer, days, required, width):
    """The union is for prefetching only. Each policy sees just its own dated close."""
    if run.BLOCK % width or len(days) != 6*run.BLOCK:
        raise ValueError("invalid input blocks")
    with screen.connect(data) as con:
        for t in ("security_industry_history", "security_status_event", "corporate_action"):
            con.execute(f"CREATE VIEW control.market.{t} AS FROM lake.market.{t}")
        calendar, pool = screen.calendar(con), screen.scope.catalog(con)
        if days != calendar[screen.HISTORY:] or pool.sha256 != run.venue.paired.ranks.CATALOG:
            raise ValueError("listing or calendar mismatch")
        screen.replay.set_market_dates(con, calendar[screen.HISTORY-1], days[-1])
        for lo in range(0, len(days), width):
            ds, prev = days[lo:lo+width], calendar[screen.HISTORY+lo-1]
            block = run.venue._batch(con, bridge, pool, ds, prev, required(lo), issuer)
            yield lo, ds, block


def replay(data, design, tape, bridge, issuer, anchors):
    days, names = list(tape), design.ANCHORS+design.ARMS
    full = list(books(names, bridge.funds, days, design.ARMS))
    parts, proofs, active = [], [], []

    def needed(lo):
        if lo % run.BLOCK == 0:
            window = days[lo:lo+run.BLOCK]
            active[:] = full + list(books(names, bridge.funds, window, ()))
        return {s for _, a, _ in active for s in a.required()}

    for lo, ds, batch in batches(data, bridge, issuer, days, needed, run.venue.STEP):
        proofs.append(batch.proof)
        for d in ds:
            market = batch.day(d)
            for _, a, seen in active:
                step(a, market, tape[d], seen)
        print("through", ds[-1], "stopped", sum(bool(a.failure) for _, a, _ in active), flush=True)
        if (lo+len(ds)) % run.BLOCK == 0:
            i = lo//run.BLOCK
            part = days[i*run.BLOCK:(i+1)*run.BLOCK]
            parts.append(finish(active[len(full):], part, design, anchors[i+1]))
    result = finish(full, days, design, anchors[0])
    run.progress(result, design.ARMS)
    return [result, *parts], proofs


def simulate(design):
    run.study.verify_plan()
    data = Path("data").resolve(strict=True)
    guard = registration(design)
    receipt = original()[0]
    if screen.sealed(data) != receipt["source"]:
        raise ValueError("different frozen source")
    previous = receipt if design is ex else design.reference()
    print("verified", design.TAG, guard["plan"], flush=True)
    tape, factors, bridge, issuer = inputs(data, design, receipt)
    print("factors", factors, flush=True)
    if design is not ex and factors["signals"]["ex"] != previous["factors"]["signals"]["ex"]:
        raise ValueError("different broker-free universe")
    sections, proofs = replay(data, design, tape, bridge, issuer, previous["accounts"])
    if registration(design) != guard or screen.sealed(data) != receipt["source"]:
        raise ValueError("study changed during run")
    return dict(
        **guard, version=VERSION, tag=design.TAG, research_only=True, automatic_promotion=False,
        snapshot=131, source=receipt["source"], original=ORIGINAL, issuer=issuer.sha256,
        fund_receipts=bridge.funds.evidence_sha256, reference=(
            ORIGINAL if design is ex else design.REFERENCE
        ), initial=book.ledger.INITIAL, tariffs=receipt["tariffs"], factors=factors,
        batches=proofs, accounts=sections,
    )


def save(prefix, design=ex):
    if (not re.fullmatch(r"\d{8}-\d{4}", prefix)
            or not re.fullmatch(r"liquidity-[a-z-]+", design.TAG)):
        raise ValueError("invalid research name")
    path = run.FOLDER / f"{prefix}-{design.TAG}-accounts.json.gz"
    if path.exists():
        raise FileExistsError(path)
    with localcontext(Context(prec=28)):
        raw = encode(simulate(design))
    blob = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(blob) > run.LIMIT:
        raise ValueError("oversize account receipt")
    with path.open("xb") as out:
        out.write(blob)
    if gzip.decompress(path.read_bytes()) != raw:
        raise ValueError("read-back failed")
    print(path.name, len(blob), sha(path), sha256(raw).hexdigest(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True)
    save(parser.parse_args().store)
