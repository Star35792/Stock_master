"""Small, checked UTF-8 spreadsheets for the broker exclusion and follow-up experiments."""

import csv
import io
from hashlib import sha256
from itertools import product
from pathlib import Path

from scripts.research import (
    liquidity_verify as verify,
    short_signal_attribution as attr,
    short_signal_tables as tables,
)

sim, p, run, ex = verify.sim, verify.p, verify.run, verify.ex
LABELS = tables.LABELS | {
    "LV": "原名单禁买证券", "BN": "剔证券低波高成交额",
    "LN": "剔证券流动性冲击", "MN": "剔证券等量",
}


def table(doc, periods, design=ex):
    labels = LABELS if design is ex else LABELS | design.LABELS
    names = design.ANCHORS+design.ARMS
    context = tuple(product(design.ARMS, p.CONTROL))
    pairs = design.PAIRS+context

    def line(sec, j, sup, fee, kind, a, b, info):
        fields = list(tables.line(sec, j, sup, fee, kind, "B", "B" if b else "", info))
        fields[7:9] = [f"{a} {labels[a]}", f"{b} {labels[b]}" if b else ""]
        return fields

    for j, (sec, rows) in enumerate(zip(doc["accounts"], periods, strict=True)):
        for n in (*names, *p.CONTROL):
            for sup, fee in tables.cases(n):
                out = p.absolute(rows, n, sup, fee)
                out["offsets"] = [i for i in run.OFFSETS if p.valid(rows[n, sup, fee, i])]
                yield line(sec, j, sup, fee, "有效户中位数", n, "", out)
        for a, b in pairs:
            for sup, fee in tables.cases(b):
                kind = "历史参照差" if b in p.CONTROL else "同户配对差"
                yield line(sec, j, sup, fee, kind, a, b, p.pair(rows, a, b, sup, fee))


def coverage(con, dates):
    """The selected stocks always start with a known label. Check for subsequent gaps."""
    records = con.execute("""
        SELECT symbol,effective_from,effective_to,industry,source_name
        FROM lake.market.security_industry_history
        WHERE effective_from<=? AND (effective_to IS NULL OR effective_to>?) ORDER BY ALL
    """, [dates[-1], dates[0]]).fetchall()
    ends = {}
    for s, start, end, label, source in records:
        if ((s in ends and ends[s] != start) or (end is not None and end <= start)
                or not label or label.strip().casefold() in ("", "unknown")
                or source != "sw_industry_history"):
            raise ValueError("missing, overlapping or unverifiable classification")
        ends[s] = end
    if not ends or any(t and str(t) <= str(dates[-1]) for t in ends.values()):
        raise ValueError("unresolved classification tail")
    return len(records), len(ends), ex.digest(records)


def trades(doc, periods, traces, data, design=ex):
    symbols = sorted({t["symbol"] for group in traces.values() for t in group})
    labels = LABELS if design is ex else LABELS | design.LABELS
    if sim.screen.sealed(data) != doc["source"]:
        raise ValueError("unverified prices")
    with sim.screen.connect(data) as con:
        market = attr.inputs(con, symbols)
        bounds = [doc["accounts"][0][k] for k in ("start", "end")]
        size, names, stamp = coverage(con, bounds)
        if stamp != doc["factors"]["industry"]:
            raise ValueError("different industry schedule")
        print("classification", size, names, stamp)
    for k, events in sorted(traces.items()):
        name, sup, fee, offset = k
        row = periods[0][k]
        if not p.valid(row):
            continue
        canonical = "L" if name not in ("BN", "MN") else "B"
        if design is not ex:
            canonical = design.mode(name)
        # The old verifier accepts B and L cash paths. Its entry predicate is checked separately.
        for t in attr.audit(market, dict(row, name=canonical), events):
            line = list(attr.line((canonical, sup, fee, offset), t))
            line[3] = f"{name} {labels[name]}"
            yield line
    if sim.screen.sealed(data) != doc["source"]:
        raise ValueError("source drift during attribution")



def csv_bytes(header, records):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(header)
    count = 0
    for line in records:
        if len(line) != len(header):
            raise ValueError("incomplete row")
        writer.writerow(line)
        count += 1
    payload = buf.getvalue().encode("utf-8-sig")
    if len(payload) > 5_000_000:
        raise ValueError("oversize research table")
    return payload, count


def export(path, checksum, design=ex):
    doc, periods, traces = verify.load(path, checksum, design)
    data = Path("data").resolve(strict=True)
    records = table(doc, periods, design)
    results = {
        "comparisons": csv_bytes(tables.HEAD, records),
        "trades": csv_bytes(attr.HEAD, trades(doc, periods, traces, data, design)),
    }
    expected = (len(design.ARMS)+len(design.ANCHORS)+len(design.PAIRS))*6
    expected += (1+len(design.ARMS))*len(p.CONTROL)*4
    if (results["comparisons"][1] != 7*expected
            or results["trades"][1] != sum(map(len, traces.values()))):
        raise ValueError("missing trades or comparisons")
    for tag, (payload, size) in results.items():
        target = path.with_name(path.name.replace("accounts.json.gz", f"{tag}.csv"))
        if not target.exists():
            with target.open("xb") as out:
                out.write(payload)
        if target.read_bytes() != payload:
            raise ValueError("different research table, no overwrite")
        print(target.name, size, len(payload), sha256(payload).hexdigest())
