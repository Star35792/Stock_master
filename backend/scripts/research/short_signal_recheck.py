"""Descriptive only: replay all distinct continuous paths, attribute P&L, discard detailed data.

No change to selection, exposure, execution, outcomes, or the pre-registered decision.
"""

import argparse
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Context, Decimal as D, localcontext
from itertools import product
from pathlib import Path
from statistics import median

from scripts.research import short_signal_attribution as attr, short_signal_pairs as pairs

run, check = attr.run, attr.check
book, screen = run.book, run.screen
FOURTH = 3  # Explicitly retrospective: strongest of the six 240-day reset periods.


def signed_blocks(values, width=run.BLOCK):
    if len(values) % width or not values or values[0] != book.ledger.INITIAL:
        raise ValueError("wrong block boundary or starting capital")
    ends = [book.ledger.INITIAL, *values[width-1::width]]
    return [b-a for a, b in zip(ends[:-1], ends[1:], strict=True)]


def replay(data, receipt, source):
    """One pass across all decision types, without the six reset books in the I/O union."""
    with ThreadPoolExecutor(max_workers=1) as workers:
        market = workers.submit(run.study.load_market)
        tape, evidence = run.panel.build(data)
        funds = market.result()
    days = list(tape)
    issuer = run.study.distribution.load_distribution()
    if (evidence != receipt["factors"] or run.breadth(tape) != receipt["coverage"]
            or funds.evidence_sha256 != receipt["fund_receipts"]
            or issuer.sha256 != receipt["issuer"] or list(funds.days[-len(days):]) != days):
        raise ValueError("different signal or market inputs")
    bridge = run.ExecutionTape(
        {d: ([(p.symbol, p.industry) for p in close.queue],) for d, close in tape.items()},
        funds, run.venue.fund.bands(funds),
    )
    accounts = {}
    for n, fee, i in product(pairs.TRIALS, book.FEES, run.OFFSETS):
        key = n, False, fee, i
        for k in ("orders_sha256", "fills_sha256", "equity_sha256"):
            if source[key][k] != source[n, True, fee, i][k]:
                raise ValueError("settlement variants differ, both need separate attribution")
        model = book.NoImpact if fee == "F" else book.Account
        setup = book.ledger.Setup(n, book.INTERVAL, i, False, fee == "stress")
        accounts[key] = model(setup, funds, days, trace=True)
    with screen.connect(data) as con:
        for table in ("security_industry_history", "security_status_event", "corporate_action"):
            con.execute(f"CREATE VIEW control.market.{table} AS FROM lake.market.{table}")
        calendar, pool = screen.calendar(con), screen.scope.catalog(con)
        if pool.sha256 != evidence["universe"] or calendar[-len(days):] != days:
            raise ValueError("changed market")
        screen.replay.set_market_dates(con, calendar[screen.HISTORY-1], days[-1])
        # A different query boundary is intentional. No pending holdings may be lost.
        for lo in range(0, len(days), 48):
            ds, prev = days[lo:lo+48], calendar[screen.HISTORY+lo-1]
            carry = {s for a in accounts.values() for s in a.required()}
            batch = run.venue._batch(con, bridge, pool, ds, prev, carry, issuer)
            for d in ds:
                market_day = batch.day(d)
                for a in accounts.values():
                    a.step(market_day, tape[d])
            if (lo+len(ds)) % run.BLOCK == 0:
                print("recheck", ds[-1], flush=True)
        names = sorted({fill[2] for a in accounts.values() for fill in a.fills})
        facts = attr.inputs(con, names)
    return accounts, facts


def account_summary(account, original, facts, fee):
    row = json.loads(json.dumps(account.record(fee), default=str))
    if not pairs.valid(row) or any(row[k] != original[k] for k in (
        "orders_sha256", "fills_sha256", "equity_sha256", "stock_actions", "exits", "audit",
    )):
        raise ValueError(f"unexpected path drift {account.setup} {fee}")
    values = [D(x[1]) for x in row["trace"]["daily"]]
    parts = signed_blocks(values)
    gains, counts, reasons = Counter(), Counter(), Counter()
    transactions = attr.audit(facts, pairs.annotate(row), check.examine(row))
    for t in transactions:
        sector = t["evidence"][0]
        gains[sector] += t["net"]
        counts[sector] += 1
        reasons[t["reason"]] += t["net"]
    if sum(parts) != sum(gains.values(), D()) or sum(parts) != sum(reasons.values(), D()):
        raise ValueError("unreconciled industry or period attribution")
    return dict(
        blocks=parts, sectors=gains, counts=counts, exit_gains=reasons, trips=len(transactions),
        positive=sum(t["net"] > 0 for t in transactions), longest=row["audit"]["max_days"],
        decisions=row["audit"]["decisions"], units=sum(t["sessions"] for t in transactions),
        sessions=len(values), rejects=len(row["trace"]["rejected"]),
    )


def describe(group):
    """Use mean amounts for additive contributions, medians for individual risk summaries."""
    if len(group) != len(run.OFFSETS):
        raise ValueError("incomplete attribution set")
    n = D(len(group))
    parts = [sum(z)/n for z in zip(*(v["blocks"] for v in group), strict=True)]
    rest = [sum(v["blocks"])-v["blocks"][FOURTH] for v in group]
    gains, counts, exits = Counter(), Counter(), Counter()
    for v in group:
        gains.update(v["sectors"])
        counts.update(v["counts"])
        exits.update(v["exit_gains"])
    if sum(parts) != sum(gains.values())/n:
        raise ValueError("cash flow summaries diverged")
    largest = max(counts, key=counts.get)
    winner = max(gains, key=gains.get)
    return dict(
        blocks=parts, mean=sum(parts), median_ex4=median(rest),
        positive_ex4=sum(a > 0 for a in rest),
        largest=(largest, counts[largest], gains[largest]/n),
        winner=(winner, counts[winner], gains[winner]/n),
        sectors=len(gains), exits={k: v/n for k, v in exits.items()},
        trips=sum(counts.values()), winners=sum(v["positive"] for v in group),
        rejected=sum(v["rejects"] for v in group), longest=max(v["longest"] for v in group),
    )


def run_check(path, checksum):
    data = Path("data").resolve(strict=True)
    receipt, views, _ = check.load(path, checksum)
    if screen.sealed(data) != receipt["source"]:
        raise ValueError("different snapshot")
    accounts, facts = replay(data, receipt, views[0])
    groups = defaultdict(list)
    while accounts:
        key, a = accounts.popitem()
        n, _, fee, _ = key
        groups[n, fee].append(account_summary(a, views[0][key], facts, fee))
    if screen.sealed(data) != receipt["source"] or run.identity() != receipt["code"]:
        raise ValueError("source or implementation changed")
    result = {f"{n}/{f}": describe(q) for (n, f), q in sorted(groups.items())}
    if len(result) != len(pairs.TRIALS)*len(book.FEES):
        raise ValueError("incomplete evidence")
    return dict(
        research_only=True, exploratory=True, accounts=checksum, results=result,
        closes=sum(x["sessions"] for q in groups.values() for x in q),
        trades=sum(x["trips"] for x in result.values()), proof=run.panel.digest(result),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    with localcontext(Context(prec=28)):
        report = run_check(run.FOLDER / args.accounts, args.sha256)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
