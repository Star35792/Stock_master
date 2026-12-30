"""Registered price and volume filters crossed with both dated liquidity portfolios."""

import argparse
import gzip
import json
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Context, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import liquidity_replay as sim

run, ex, screen = sim.run, sim.ex, sim.screen
PLAN = "20261230-0012-liquidity-factors-plan.md"
PLAN_SHA = "a0be9c04d465f32a8545039593b8ab16dd7e5834dcbe1e198d7fb58db2565f5e"
TAG = "liquidity-factors"
REFERENCE = (
    "20261229-2353-liquidity-exclusion-accounts.json.gz",
    "01098aa768aa1445983123bc74890b2fe425ee38738f09c8dee31d92e04d05f2",
)
POOLS = ("", "N")
RULES = {"C": "当日量回落", "T": "前段趋势", "R": "五日回撤"}
ANCHORS = ("B", "L", "BN", "LN")
ARMS = tuple(k+u+j for u in POOLS for j in RULES for k in "BLM")
PAIRS = tuple(
    pair for u in POOLS for j in RULES for pair in (
        ("B"+u+j, "B"+u), ("L"+u+j, "L"+u), ("L"+u+j, "M"+u+j),
        ("L"+u+j, "B"+u+j), ("M"+u+j, "L"+u),
    )
)
LABELS = {
    name: ("剔证券" if "N" in name else "") + RULES[name[-1]]
    + {"B": "单项", "L": "与冲击", "M": "等量冲击"}[name[0]]
    for name in ARMS
}


def restricted(name):
    return "N" in name


def mode(name):
    if name not in ARMS:
        raise ValueError("unknown factor account")
    return "B" if name[0] == "B" else "L"


def passes(rule, signals):
    m60, m20, reversal, pressure = signals
    if rule == "C":
        return pressure is not None and pressure <= 0
    if rule == "T":
        return m60 is not None and m20 is not None and m60 > m20
    if rule == "R":
        return reversal is not None and reversal > 0
    raise ValueError("unregistered rule")


def choices(close, u, signals):
    broad, liquid = close.queue, close.candidates("L")
    result = {"B"+u: broad, "L"+u: liquid}
    for j in RULES:
        members = {p.symbol for p in broad if passes(j, signals[p.symbol])}
        alone = tuple(p for p in broad if p.symbol in members)
        both = tuple(p for p in liquid if p.symbol in members)
        matched = liquid[:len(both)]
        if (len(both) != len(matched)
                or both != tuple(p for p in alone if close.evidence[p.symbol].passes("L"))):
            raise ValueError("different common sample or matched count")
        result.update({"B"+u+j: alone, "L"+u+j: both, "M"+u+j: matched})
    frames = {}
    for name, queue in result.items():
        if u:
            frames[name] = ex.frame(name, close, queue)
        else:
            frames[name] = ex.Frame(close.day, name, queue, close.evidence, close.trend)
    return frames


def select(full, reduced, rows, journal=None):
    if full is None or full.day != reduced.day:
        raise ValueError("different listing calendars")
    need = {v.symbol for close in (full, reduced) for v in close.queue}
    signals = {r[1]: r[4:8] for r in rows if r[1] in need and r[0] == full.day}
    if need != signals.keys():
        raise ValueError("incomplete explanatory readings")
    for close in (full, reduced):
        for pick in close.queue:
            if signals[pick.symbol][1] != close.evidence[pick.symbol].m20:
                raise ValueError("changed as-of trend")
    if journal is not None:
        journal[full.day] = signals
    frames = choices(full, "", signals) | choices(reduced, "N", signals)
    return {n: frames[n] for n in ANCHORS+ARMS}


def reference(original=None):
    """Combine two verified archives solely as a panel of comparison paths."""
    if original is None:
        original = sim.original()[0]
    path = run.FOLDER / REFERENCE[0]
    if sim.sha(path) != REFERENCE[1]:
        raise ValueError("different exclusion experiment")
    ref = json.loads(gzip.decompress(path.read_bytes()))
    if (ref["source"] != original["source"] or ref["tariffs"] != original["tariffs"]
            or ref["code"] != sim.registration(ex)["code"] or ref["plan"] != ex.PLAN_SHA):
        raise ValueError("inconsistent prior experiment")
    for sec, base in zip(ref["accounts"], original["accounts"], strict=True):
        if any(sec[k] != base[k] for k in run.legacy.CALENDAR):
            raise ValueError("unpaired reference dates")
        sec["accounts"].extend(r for r in base["accounts"] if r["name"] in ("B", "L"))
    return ref


def inputs(data, design, receipt, *, width=screen.BLOCK):
    journal = {}

    def choose(full, reduced, rows):
        return select(full, reduced, rows, journal)

    with ThreadPoolExecutor(max_workers=1) as workers:
        market = workers.submit(run.study.load_market)
        tape, factors = ex.build(
            data, receipt["factors"], with_full=True, choose=choose, width=width,
        )
        funds = market.result()
    issuer = run.study.distribution.load_distribution()
    if (funds.evidence_sha256 != receipt["fund_receipts"] or issuer.sha256 != receipt["issuer"]
            or list(funds.days[-len(tape):]) != list(tape)):
        raise ValueError("different frozen calendar")
    candidates, counts = {}, Counter()
    for d, frames in tape.items():
        if tuple(frames) != design.ANCHORS+design.ARMS or any(d != f.day for f in frames.values()):
            raise ValueError("changed cross-section")
        candidates[d] = (sorted({
            (p.symbol, p.industry) for frame in frames.values() for p in frame.queue
        }),)
        counts["opportunities"] += len(journal[d])
        counts["missing"] += sum(None in v for v in journal[d].values())
        for u in POOLS:
            for j in RULES:
                selected = {v.symbol for v in frames["L"+u+j].queue}
                head = {v.symbol for v in frames["M"+u+j].queue}
                counts["overlap_"+u+j] += len(selected & head)
                counts["changed_"+u+j] += selected != head
    facts = list(journal.items())
    factors.update(readings=facts, readings_sha256=ex.digest(facts), coverage=counts)
    return tape, factors, run.ExecutionTape(candidates, funds, run.venue.fund.bands(funds)), issuer


def validate_trade(t, market, name):
    """Validate the relationship to the base L signal. Raw feature checks run on all queue rows."""
    if (t["signal"] not in market.index or t["symbol"] not in market.labels
            or not sim.check.decision(mode(name), t["evidence"])
            or restricted(name) and t["evidence"][0] == ex.SECTOR):
        raise ValueError("invalid entry signal")


def simulate():
    design = sys.modules[__name__]
    run.study.verify_plan()
    data = Path("data").resolve(strict=True)
    guard = sim.registration(design)
    original = sim.original()[0]
    parent = reference(original)
    if screen.sealed(data) != original["source"]:
        raise ValueError("different frozen source")
    print("verified", TAG, guard["plan"], flush=True)
    tape, factors, bridge, issuer = inputs(data, design, original)
    if factors["signals"] != parent["factors"]["signals"]:
        raise ValueError("different eligible pool")
    print("verified baskets", factors["coverage"], factors["breadth"], flush=True)
    sections, proofs = sim.replay(data, design, tape, bridge, issuer, parent["accounts"])
    if sim.registration(design) != guard or screen.sealed(data) != original["source"]:
        raise ValueError("changed during study")
    return dict(
        **guard, version=sim.VERSION, tag=TAG, research_only=True, automatic_promotion=False,
        snapshot=131, source=original["source"], original=sim.ORIGINAL, issuer=issuer.sha256,
        fund_receipts=bridge.funds.evidence_sha256, reference=REFERENCE,
        initial=sim.book.ledger.INITIAL, tariffs=original["tariffs"], factors=factors,
        batches=proofs, accounts=sections,
    )


def save(prefix):
    if not re.fullmatch(r"\d{8}-\d{4}", prefix):
        raise ValueError("expected a timestamp")
    target = run.FOLDER / f"{prefix}-{TAG}-accounts.json.gz"
    if target.exists():
        raise FileExistsError(target)
    with localcontext(Context(prec=28)):
        raw = sim.encode(simulate())
    blob = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(blob) > run.LIMIT:
        raise ValueError("oversize account archive")
    with target.open("xb") as out:
        out.write(blob)
    if gzip.decompress(target.read_bytes()) != raw:
        raise ValueError("receipt read-back failed")
    print(target.name, len(blob), sim.sha(target), sha256(raw).hexdigest(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True)
    save(parser.parse_args().store)
