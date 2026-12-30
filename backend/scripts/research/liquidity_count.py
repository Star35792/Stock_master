"""Post-hoc diagnostic only. A pair of untuned half lists and the equal-count tail."""

import gzip
import json
import re
import sys
from collections import Counter
from decimal import Context, localcontext
from pathlib import Path
from types import SimpleNamespace

from scripts.research import (
    liquidity_factors as previous,
    liquidity_recheck as recheck,
    liquidity_stability as stats,
)

sim, ex, run = previous.sim, previous.ex, previous.run
verify = recheck.verify
PLAN = "20261230-0046-liquidity-count-plan.md"
PLAN_SHA = "fdcd0c5650da04574f21d7b06a355ae7ce0042c5f1fa11a6f316467e54c7ea98"
TAG = "liquidity-count"
REFERENCE, reference = previous.REFERENCE, previous.reference
QUOTA_SOURCE = (
    "20261230-0014-liquidity-factors-accounts.json.gz",
    "dfc0741982c351c81c8cb0bfe10bd6719d00bd663d7931df89f38651958d1ac3",
)
ANCHORS = ("L", "LN")
ARMS = ("H0", "H1", "Z", "HN0", "HN1", "ZN")
DYNAMIC = ("MT", "MNT")
PAIRS = tuple(
    pair for u in previous.POOLS for control in ("H"+u+"0", "H"+u+"1", "Z"+u)
    for pair in (("M"+u+"T", control), (control, "L"+u))
)
LABELS = previous.LABELS | {
    "H0": "偶日向上取半", "H1": "奇日向上取半", "Z": "等量尾部",
    "HN0": "剔证券偶日向上取半", "HN1": "剔证券奇日向上取半", "ZN": "剔证券等量尾部",
}
restricted = previous.restricted


def mode(name):
    if name not in ARMS:
        raise ValueError("unknown diagnostic")
    return "L"


def validate_trade(t, market, name):
    if (t["signal"] not in market.index or not sim.check.decision(mode(name), t["evidence"])
            or restricted(name) and t["evidence"][0] == ex.SECTOR):
        raise ValueError("different liquidity screen")


def controls(day_index, frame, dynamic, u):
    n, k = len(frame.queue), len(dynamic.queue)
    if (frame.day != dynamic.day or k > n or dynamic.queue != frame.queue[:k]
            or frame.name != "L"+u or dynamic.name != "M"+u+"T"):
        raise ValueError("different participation or source")
    head = (n+int(day_index % 2 == 0))//2
    queues = {
        "H"+u+"0": frame.queue[:head], "H"+u+"1": frame.queue[:n-head],
        "Z"+u: frame.queue[n-k:],
    }
    return {n: frame._replace(name=n, queue=q) for n, q in queues.items()}


def diagnostic(full):
    tape, counts, hashes = {}, Counter(), []
    for i, (d, base) in enumerate(full.items()):
        frames = {n: base[n] for n in ANCHORS}
        for u in previous.POOLS:
            original, trend = base["L"+u], base["M"+u+"T"]
            frames.update(controls(i, original, trend, u))
            chosen = {c.symbol for c in trend.queue}
            overlap = {c.symbol for c in frames["Z"+u].queue} & chosen
            counts["overlap_"+u+"T"] += len(overlap)
            counts["different_"+u+"T"] += len(overlap) < len(chosen)
        frames.update({n: base[n] for n in DYNAMIC})
        if tuple(frames) != ANCHORS+ARMS+DYNAMIC:
            raise ValueError("missing control")
        counts.update(ex.breadth(frames, tuple(frames)))
        hashes.append((d, {n: f.queue for n, f in frames.items()}))
        tape[d] = frames
    for u in previous.POOLS:
        if (counts["H"+u+"0"]+counts["H"+u+"1"] != counts["L"+u]
                or counts["Z"+u] != counts["M"+u+"T"]):
            raise ValueError("incorrect daily counts")
    return tape, counts, ex.digest(hashes)


def inputs(data, design, receipt, *, width=sim.screen.BLOCK):
    tape, facts, bridge, issuer = previous.inputs(data, previous, receipt, width=width)
    archive = verify.read(run.FOLDER / QUOTA_SOURCE[0], QUOTA_SOURCE[1], previous)
    if sim.encode(facts) != sim.encode(archive["factors"]):
        raise ValueError("different price-volume experiment")
    new, counts, proof = diagnostic(tape)
    fields = ("calendar", "signals", "industry", "universe")
    return new, dict(
        **{k: facts[k] for k in fields}, breadth=counts, queues=proof, full=facts["queues"],
    ), bridge, issuer


def check_dynamic(sections, archive):
    for sec, older in zip(sections, archive["accounts"], strict=True):
        if any(str(sec[k]) != str(older[k]) for k in run.legacy.CALENDAR):
            raise ValueError("unpaired account dates")
        rerun = [r for r in sec["accounts"] if r["name"] in DYNAMIC]
        expected = [r for r in older["accounts"] if r["name"] in DYNAMIC]
        verify.census(rerun, DYNAMIC)
        verify.census(expected, DYNAMIC)
        if sim.encode(sorted(rerun, key=sim.key)) != sim.encode(sorted(expected, key=sim.key)):
            raise ValueError("different dynamic count path")
        sec["dynamic_sha256"] = ex.digest(sorted(expected, key=sim.key))
        sec["accounts"] = [r for r in sec["accounts"] if r["name"] not in DYNAMIC]


def evidence(periods):
    answer = {}
    for left, right in PAIRS:
        checks = sim.pairs.gate(periods[0], left, right)
        both = []
        for sup in (False, True):
            base = stats.gains(periods, left, right, sup, "base")
            fees = sim.pairs.pair(periods[0], left, right, sup, "F")["total"]
            both.append(
                base["positive_windows"] >= 4 and base["positive_phases"] >= 4
                and fees is not None and fees >= 0
            )
        answer[left+"-"+right] = dict(
            continuous=checks, consistency=both, passed=all(both) and checks["passed"],
        )
    return answer


def save(prefix):
    if not re.fullmatch(r"\d{8}-\d{4}", prefix):
        raise ValueError("expected a timestamp")
    target = run.FOLDER / f"{prefix}-{TAG}-accounts.json.gz"
    if target.exists():
        raise FileExistsError(target)
    design = sys.modules[__name__]
    data = Path("data").resolve(strict=True)
    guard = sim.registration(design)
    run.study.verify_plan()
    original = sim.original()[0]
    parent = reference(original)
    if sim.screen.sealed(data) != original["source"]:
        raise ValueError("different market")
    with localcontext(Context(prec=28)):
        print("verified", TAG, guard["plan"], flush=True)
        prepared = inputs(data, design, original)
        tape, factors, bridge, issuer = prepared
        print("coverage", factors["breadth"], flush=True)
        policies = SimpleNamespace(ANCHORS=ANCHORS, ARMS=ARMS+DYNAMIC)
        sections, proofs = sim.replay(data, policies, tape, bridge, issuer, parent["accounts"])
        archive = verify.read(run.FOLDER / QUOTA_SOURCE[0], QUOTA_SOURCE[1], previous)
        check_dynamic(sections, archive)
        if sim.registration(design) != guard or sim.screen.sealed(data) != original["source"]:
            raise ValueError("changed during replay")
        raw = sim.encode(dict(
            **guard, version=sim.VERSION, tag=TAG, research_only=True, automatic_promotion=False,
            snapshot=131, source=original["source"], original=sim.ORIGINAL, issuer=issuer.sha256,
            fund_receipts=bridge.funds.evidence_sha256, reference=REFERENCE,
            quota_source=QUOTA_SOURCE, initial=sim.book.ledger.INITIAL, tariffs=original["tariffs"],
            factors=factors, batches=proofs, accounts=sections,
        ))
        del archive, sections, original, parent
        blob = gzip.compress(raw, compresslevel=6, mtime=0)
        if len(blob) > run.LIMIT:
            raise ValueError("oversize diagnostic archive")
        with target.open("xb") as out:
            out.write(blob)
        if gzip.decompress(target.read_bytes()) != raw:
            raise ValueError("invalid read-back")
        checksum = sim.sha(target)
        print(target.name, len(blob), checksum, flush=True)
        doc, periods, _ = verify.load(target, checksum, design)
        print("DECISIONS", json.dumps(evidence(periods), default=str), flush=True)
        audit = recheck.summarize(data, prepared, checksum, doc, periods[0], design)
        print("AUDIT", json.dumps(audit, default=str, ensure_ascii=False), flush=True)
