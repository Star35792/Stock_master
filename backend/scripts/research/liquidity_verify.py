"""Read back the sealed account experiments, checking all offsets, dates and costs."""

import gzip
import json
from decimal import Decimal as D
from hashlib import sha256
from itertools import product

from scripts.research import liquidity_replay as sim

run, check, p, ex = sim.run, sim.check, sim.pairs, sim.ex


def read(path, checksum, design=ex):
    if (path.parent != run.FOLDER or not path.name.endswith(f"-{design.TAG}-accounts.json.gz")
            or path.stat().st_size > run.LIMIT):
        raise ValueError("invalid research archive")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != checksum:
        raise ValueError("changed experiment")
    doc = json.loads(gzip.decompress(raw))
    guard = sim.registration(design)
    if (doc["research_only"] is not True or doc["automatic_promotion"] is not False
            or doc["tag"] != design.TAG or doc["version"] != sim.VERSION
            or doc["snapshot"] != 131 or tuple(doc["original"]) != sim.ORIGINAL
            or any(doc[k] != v for k, v in guard.items())):
        raise ValueError("unexpected contract or research code")
    return doc


def census(rows, names):
    expected = set(product(names, (False, True), sim.book.FEES, run.OFFSETS))
    if len(rows) != len(expected) or {sim.key(r) for r in rows} != expected:
        raise ValueError("missing, unexpected or duplicated household")


def verify_row(r, section):
    if not p.valid(r):
        if not r.get("blocked") or not r["failed_on"]:
            raise ValueError("missing failure evidence")
        return
    a, n = r["audit"], r["trades"]
    if (r["completed_closes"] != section["sessions"] or D(r["pending_tax"])
            or a.get("max_days", 0) > 31 or sum(r["sources"].values()) != n
            or n != 2*sum(r["exits"].values()) or n != 2*a.get("bought", 0)
            or a.get("orders", 0) != n+a["rejected_buys"]+a["rejected_sales"]
            or len(r["blocks"]) != section["sessions"]//run.BLOCK
            or sum(map(D, r["blocks"])) != D(r["final"])-sim.book.ledger.INITIAL):
        raise ValueError(f"inconsistent account {sim.key(r)}")


def traces_of(row, design):
    # Validate orders against the original B or L decision, plus the new rule's evidence.
    mode = "B" if row["name"] in ("BN", "MN") else "L"
    if design is not ex:
        mode = design.mode(row["name"])
    trips = check.examine(dict(row, name=mode))
    for k, d, *ev in row["trace"]["events"]:
        if k == "screen":
            for s, evidence in ev[1].items():
                if evidence[0] == ex.SECTOR and (design is ex or design.restricted(row["name"])):
                    raise ValueError(f"forbidden broker signal {s} {d}")
    return trips



def merge(doc, design, parent, periods):
    """A new study may refer to old controls only through verified receipt paths."""
    anchors, traces = design.ANCHORS, {}
    ref = sim.ORIGINAL if design is ex else design.REFERENCE
    if (tuple(doc["reference"]) != ref or len(doc["accounts"]) != 7
            or any(doc[k] != parent[k] for k in (
                "source", "initial", "issuer", "fund_receipts", "tariffs",
            )) or any(doc["factors"][k] != parent["factors"][k] for k in (
                "calendar", "universe", "industry",
            ))):
        raise ValueError("reference evidence drift")
    for j, (section, rows, old) in enumerate(zip(
        doc["accounts"], periods, parent["accounts"], strict=True,
    )):
        if any(section[k] != old[k] for k in run.legacy.CALENDAR):
            raise ValueError("date mismatch")
        base = {sim.key(r): sim.comparable(r) for r in old["accounts"] if r["name"] in anchors}
        census(list(base.values()), anchors)
        proof = ex.digest([base[k] for k in sorted(base)])
        if len(base) != section["matched"] or proof != section["anchors_sha256"]:
            raise ValueError("anchor mismatch")
        census(section["accounts"], design.ARMS)
        for r in section["accounts"]:
            k = sim.key(r)
            verify_row(r, section)
            if k in rows:
                raise ValueError("redefined account")
            rows[k] = p.annotate(r)
            if "trace" in r:
                if j or k in traces:
                    raise ValueError("unexpected replay trace")
                traces[k] = traces_of(r, design)
    if set(traces) != {(n, False, f, 0) for n in design.ARMS for f in ("F", "base")}:
        raise ValueError("incomplete trace grid")
    return traces


def load(path, checksum, design=ex):
    doc = read(path, checksum, design)
    parent, periods, _ = sim.original()
    if design is not ex:
        first = read(run.FOLDER / design.REFERENCE[0], design.REFERENCE[1])
        merge(first, ex, parent, periods)
        parent = design.reference()
        if hasattr(design, "QUOTA_SOURCE"):
            if tuple(doc["quota_source"]) != design.QUOTA_SOURCE:
                raise ValueError("different matched control")
            name, signature = design.QUOTA_SOURCE
            previous = read(run.FOLDER / name, signature, design.previous)
            merge(previous, design.previous, parent, periods)
            if doc["factors"]["full"] != previous["factors"]["queues"]:
                raise ValueError("different candidate queues")
            for sec, anchor in zip(doc["accounts"], previous["accounts"], strict=True):
                rows = [r for r in anchor["accounts"] if r["name"] in design.DYNAMIC]
                if sec["dynamic_sha256"] != ex.digest(sorted(rows, key=sim.key)):
                    raise ValueError("different dynamic paths")
        if doc["factors"]["signals"]["ex"] != first["factors"]["signals"]["ex"]:
            raise ValueError("changed broker-free selection")
    elif doc["factors"]["signals"]["all"] != parent["factors"]["signals"]:
        raise ValueError("changed original selection")
    return doc, periods, merge(doc, design, parent, periods)


def gate(periods, a, b):
    result = p.gate(periods[0], a, b)
    sector_days = sum(
        len(row.get("broker_exposures", []))
        for (name, *_), row in periods[0].items() if name in (a, b)
    )
    result["broker_touches"] = sector_days
    return result
