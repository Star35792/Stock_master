"""Verify both liquidation receipts and the matched household decision rule."""

import gzip
import json
from collections import Counter
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace

from scripts.research import (
    liquidity_exit_events as ev,
    liquidity_exit_inputs as source,
    liquidity_exit_replay as replay,
    liquidity_exit_rules as rules,
    liquidity_stability as stability,
    liquidity_verify as verify,
)

run, book, sim, p = source.run, source.book, source.sim, verify.p
DESIGN = SimpleNamespace(
    ANCHORS=rules.ANCHORS, ARMS=rules.ARMS, LABELS=rules.LABELS, PAIRS=rules.PAIRS,
    REFERENCE=sim.ORIGINAL, mode=lambda _: "L", restricted=lambda _: False,
)


def read(prefix, part, checksum, parent):
    path = source.path_for(prefix, part)
    if path.stat().st_size > run.LIMIT:
        raise ValueError("oversize archive")
    blob = path.read_bytes()
    if sha256(blob).hexdigest() != checksum:
        raise ValueError("unexpected archive fingerprint")
    doc = json.loads(gzip.decompress(blob))
    guard = source.identity(ev) if part == "events" else source.identity(rules, replay)
    if (doc["version"] != source.VERSION or doc["part"] != part
            or doc["research_only"] is not True or doc["automatic_promotion"] is not False
            or doc["snapshot"] != 131 or tuple(doc["original"]) != sim.ORIGINAL
            or any(doc[k] != parent[k] for k in (
                "initial", "source", "factors", "issuer", "fund_receipts",
            )) or any(doc[k] != v for k, v in guard.items())):
        raise ValueError("different data, entry signal or registered procedure")
    batches = doc["proof" if part == "events" else "batches"]
    other = parent["batches"]["separate"]
    if any(any(a[k] != b[k] for k in ("start", "end", "sessions"))
           for a, b in zip(batches, other, strict=True)):
        raise ValueError("mismatched market calendar")
    return doc


def accounts(prefix, checksum):
    parent, periods, _ = sim.original()
    doc = read(prefix, "accounts", checksum, parent)
    if doc["tag"] != source.TAG:
        raise ValueError("wrong experiment")
    return doc, periods, verify.merge(doc, DESIGN, parent, periods)


def check_trial(t, maximum):
    if t["status"] != "filled":
        if ("outcomes" in t or not (t["status"] == "no_order"
                                   or t["status"].startswith(("rejected:", "blocked:")))):
            raise ValueError("unexplained missing purchase")
        return
    n, px, costs = t["quantity"], D(t["price"]), D(t["fee"])
    if (n <= 0 or n % 100 or px <= 0 or costs < 1
            or px*n+costs > book.ledger.INITIAL*book.orders.SEAT
            or len(t["outcomes"]) != maximum):
        raise ValueError("invalid event position")
    exceptional = set()
    for k, row in enumerate(t["outcomes"], 1):
        if row is not None:
            age, pnl = row
            if age < k or age > maximum+book.RETRIES or not D(pnl).is_finite():
                raise ValueError("invalid sale date or return")
            if age == k:
                continue
        exceptional.add(str(k))
        if (t["exceptions"][str(k)][0] == "ok") != (row is not None):
            raise ValueError("invalid sale exception")
    if exceptional != set(t["exceptions"]):
        raise ValueError("missing or duplicated exceptions")


def events(prefix, checksum):
    parent = sim.original()[0]
    doc = read(prefix, "events", checksum, parent)
    days = list(map(date.fromisoformat, doc["dates"]))
    if (days != sorted(set(days)) or run.panel.digest(days) != parent["factors"]["calendar"]
            or run.panel.digest(doc["events"]) != doc["events_sha256"]):
        raise ValueError("inconsistent calendar or opportunity fingerprint")
    spans = {}
    for i in range(len(days)):
        end = ev.window_end(days, i)
        if end is not None:
            spans[i] = end-i-1-book.RETRIES
    keys, counts, sizes = set(), Counter(signal_dates=len(spans)), Counter()
    for row in doc["events"]:
        i, n = row["i"], row["cap"]
        key = i, row["symbol"]
        if (key in keys or spans.get(i) != n or not (row["L"] or row["ML"])
                or len(row["activity"]) != n or set(row["activity"]) - set("01?")
                or set(row["trials"]) != set(book.FEES)):
            raise ValueError("invalid opportunity")
        keys.add(key)
        sizes[i] += int(row["L"])-int(row["ML"])
        counts.update(L=row["L"], ML=row["ML"], overlap=row["L"] and row["ML"], unique=1)
        for t in row["trials"].values():
            check_trial(t, n)
    counts.update({f"tail_{k}": parent["coverage"]["L"]-counts[k] for k in ("L", "ML")})
    if any(sizes.values()) or dict(counts) != doc["counts"]:
        raise ValueError("invalid matched populations")
    return doc


def verdict(periods):
    if len(periods) != 7:
        raise ValueError("missing continuous or reset period")
    output = {}
    for n in rules.ARMS:
        test = p.gate(periods[0], n, "L")
        reasons = test["reasons"].copy()
        by_case, coverage_issues = {}, []
        for sup in (False, True):
            label = "supplemental" if sup else "strict"
            gains = {f: stability.gains(periods, n, "L", sup, f) for f in book.FEES}
            by_case[label] = gains
            if gains["F"]["delta"] is None or gains["F"]["delta"] < 0:
                reasons.append(label+"_F")
            if gains["base"]["positive_windows"] < 4 or gains["base"]["positive_phases"] < 4:
                reasons.append(label+"_stability")
            for j, rows in enumerate(periods):
                for f in book.FEES:
                    paired = p.pair(rows, n, "L", sup, f)
                    if paired["n"] < p.THRESHOLD or paired["missing_sharpe"]:
                        flag = f"{label}_{j}_{f}_incomplete"
                        coverage_issues.append(flag)
                        if not j:
                            reasons.append(flag)
        if any(r.get("overdue") for rows in periods for (key, *_), r in rows.items()
               if key in (n, "L")):
            reasons.append("late")
        output[n] = dict(gate=test, cases=by_case, reasons=reasons, passed=not reasons,
                         coverage_issues=coverage_issues)
    return output
