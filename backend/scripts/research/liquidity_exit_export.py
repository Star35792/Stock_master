"""Checked, bounded CSV exports. Input archives use separate signatures for events and books."""

from hashlib import sha256

from scripts.research import (
    liquidity_exit_audit as audit,
    liquidity_exit_check as check,
    liquidity_exit_profile as profile,
    liquidity_export as export,
)

source, sim, run = check.source, check.sim, check.run
allocation = audit.allocation


def write(prefix, label, head, records, count):
    if label not in ("curve", "comparisons", "trades", "ages", "matching"):
        raise ValueError("unknown summary")
    raw, n = export.csv_bytes(head, records)
    if not n or n != count:
        raise ValueError("incomplete summary")
    target = source.path_for(prefix, "events").with_name(f"{prefix}-{source.TAG}-{label}.csv")
    if not target.exists():
        with target.open("xb") as out:
            out.write(raw)
    if target.read_bytes() != raw:
        raise ValueError("summary mismatch, refusing to overwrite")
    print(target.name, n, len(raw), sha256(raw).hexdigest(), flush=True)


def curve(prefix, event_checksum):
    doc = check.events(prefix, event_checksum)
    result = {f: profile.summarize(doc["events"], f) for f in check.book.FEES}
    expected = sum(len(r["rows"]) for r in result.values())*len(profile.MEASURES)
    write(prefix, "curve", profile.HEAD, profile.table(result), expected)
    return result


def comparison(prefix, account_checksum):
    doc, periods, _ = check.accounts(prefix, account_checksum)
    count = (len(check.rules.ARMS)+len(check.rules.ANCHORS)+len(check.rules.PAIRS))*6
    count += (1+len(check.rules.ARMS))*len(check.p.CONTROL)*4
    write(prefix, "comparisons", export.tables.HEAD, export.table(doc, periods, check.DESIGN),
          7*count)
    return check.verdict(periods)


def ledgers(prefix, account_checksum, result):
    doc, periods, traces = check.accounts(prefix, account_checksum)
    paired = sum(check.p.valid(r) for r in doc["accounts"][0]["accounts"]
                 if not r["supplemental"])
    ages = result["ages"]
    for f in check.book.FEES:
        for i in run.OFFSETS:
            x = periods[0]["L", False, f, i]
            z = [r for r in ages if r[1] == export.tables.SCENARIOS[f] and r[2] == i]
            if (sum(r[11] for r in z) != x["final"]-check.book.ledger.INITIAL
                    or sum(r[5] for r in z) != x["audit"]["bought"]
                    or sum(r[4] for r in z) != x["audit"]["held_sessions"]):
                raise ValueError("age reconciliation is incomplete")
    for (n, f, i), r in result["comparisons"].items():
        if r["delta"] != periods[0][n, False, f, i]["final"]-periods[0]["L", False, f, i]["final"]:
            raise ValueError("difference does not match the archived results")
    write(prefix, "matching", allocation.PAIR_HEAD, result["portfolio"], paired)
    write(prefix, "ages", allocation.AGE_HEAD, ages, len(ages))
    write(prefix, "trades", export.attr.HEAD, result["samples"], sum(map(len, traces.values())))


def verify_all(prefix, event_checksum, account_checksum):
    inputs = source.prepare()
    audit.confirm_events(inputs, prefix, event_checksum)
    result = audit.confirm_accounts(inputs, prefix, account_checksum)
    ledgers(prefix, account_checksum, result)
    curve(prefix, event_checksum)
    return comparison(prefix, account_checksum)
