"""Run the registered short-term accounts offline from the backend owning the frozen data."""

import argparse
import gzip
import json
import re
from collections import Counter
from dataclasses import asdict
from decimal import Context, localcontext
from hashlib import sha256
from itertools import product
from pathlib import Path
from statistics import median
from typing import NamedTuple

from scripts.research import (
    income_study as legacy,
    replay_mixed_accounts as study,
    short_signal_book as book,
    short_signal_panel as panel,
)

screen, venue = panel.screen, study.venue
ROOT = Path(__file__).resolve().parents[3]
FOLDER = ROOT / "deliverables" / "research"
PLAN = ROOT / "aiDoc" / "research" / "20261229-2228-short-signals-plan.md"
PLAN_SHA = "d80e33a80097ef30114b28bdf35525fc53fa61ef5b289fbee5573fbce27fbfd4"
PRIMARY = ("B", "L", "I", "LI")
OFFSETS = tuple(range(0, 60, 3))
BLOCK = 240
LIMIT = 16_000_000
VERSION = "short_close_replay_v1"


class ExecutionTape(NamedTuple):
    """The existing batch loader requires the symbol and label for every eligible pick."""

    tape: dict
    funds: object
    limits: dict


def identity():
    files = (
        Path(__file__), Path(panel.__file__), Path(book.__file__), Path(book.pure.__file__),
        Path(book.orders.__file__), Path(book.ledger.__file__), Path(book.ledger.shares.__file__),
        Path(venue.__file__), Path(book.ledger.metrics.__file__), Path(screen.replay.__file__),
        Path(venue.w.attribution.small.__file__), Path(panel.industries.__file__),
        Path(panel.ranks.__file__), Path(study.__file__),
        ROOT / "backend" / "app" / "backtest" / "cash_fees.py",
        ROOT / "backend" / "app" / "backtest" / "cash_dividend_tax.py",
        ROOT / "backend" / "app" / "market" / "cash_trading.py",
        ROOT / "backend" / "scripts" / "factors" / "backfill_warm_factors.py",
    )
    return screen.fingerprints() | {p.name: sha256(p.read_bytes()).hexdigest() for p in files}


def accounts(names, funds, days):
    for name, offset, sup, fee in product(names, OFFSETS, (False, True), book.FEES):
        setup = book.ledger.Setup(name, book.INTERVAL, offset, sup, fee == "stress")
        trace = (
            len(days) > BLOCK and not offset and name in PRIMARY and fee in ("F", "base")
        )
        cls = book.NoImpact if fee == "F" else book.Account
        yield fee, cls(setup, funds, days, trace=trace)


def finish(active, days, names):
    rows = [b.record(fee) for fee, b in active]
    if len(rows) != 120*len(names):
        raise ValueError("incomplete trial")
    return dict(
        start=days[0], end=days[-1], sessions=len(days), calendar_sha256=panel.digest(days),
        accounts=rows,
    )


def progress(section, names):
    print(section["start"], section["end"], flush=True)
    for name in names:
        group = [r for r in section["accounts"] if r["name"] == name]
        complete = [r for r in group if "blocked" not in r]
        central = {
            fee: str(median(z)) if (z := [
                r["total"] for r in complete if r["supplemental"] and r["fee"] == fee
            ]) else None for fee in book.FEES
        }
        print(name, len(complete), "of", len(group), central, flush=True)


def replay(data, tape, bridge, issuer, names):
    """Use future symbols only for batched I/O. Submit only this close's ranked subset."""
    days, windows, proofs = list(tape), [], []
    full = list(accounts(names, bridge.funds, days))
    with screen.connect(data) as con:
        for table in ("security_industry_history", "security_status_event", "corporate_action"):
            con.execute(f"CREATE VIEW control.market.{table} AS FROM lake.market.{table}")
        calendar, pool = screen.calendar(con), screen.scope.catalog(con)
        if days != calendar[screen.HISTORY:] or pool.sha256 != venue.paired.ranks.CATALOG:
            raise ValueError("execution calendar or listing mismatch")
        screen.replay.set_market_dates(con, calendar[screen.HISTORY-1], days[-1])
        step = venue.STEP
        if BLOCK % step or len(days) != 6*BLOCK:
            raise ValueError("unexpected execution calendar")
        for lo in range(0, len(days), step):
            if lo % BLOCK == 0:
                window = days[lo:lo+BLOCK]
                part = list(accounts(names, bridge.funds, window))
                active = full+part
            ds, previous = days[lo:lo+step], calendar[screen.HISTORY+lo-1]
            needed = {s for _, b in active for s in b.required()}
            batch = venue._batch(con, bridge, pool, ds, previous, needed, issuer)
            proofs.append(batch.proof)
            for d in ds:
                market, close = batch.day(d), tape[d]
                for _, account in active:
                    account.step(market, close)
            print("through", ds[-1], "stopped", sum(bool(b.failure) for _, b in active),
                  flush=True)
            if (lo+step) % BLOCK == 0:
                windows.append(finish(part, window, names))
    result = finish(full, days, names)
    progress(result, names)
    return [result, *windows], proofs


def breadth(tape):
    stats = Counter()
    for close in tape.values():
        sets = {name: {p.symbol for p in close.candidates(name)} for name in PRIMARY}
        if sets["L"] & sets["I"] != sets["LI"]:
            raise ValueError("joint membership mismatch")
        for name, group in sets.items():
            stats[name] += len(group)
            stats[name+"_flat"] += not group
            if name == "B":
                continue
            matching = close.candidates("M"+name)
            if len(group) != len(matching) or matching != close.queue[:len(group)]:
                raise ValueError("failed cardinality control")
            stats[name+"_matched"] += len(group & {p.symbol for p in matching})
    return dict(stats)


def simulate():
    study.verify_plan()
    data = Path("data").resolve(strict=True)
    code, source = identity(), screen.sealed(data)
    if sha256(PLAN.read_bytes()).hexdigest() != PLAN_SHA:
        raise ValueError("changed registration")
    print("verified source", source, flush=True)
    tape, factors = panel.build(data)
    print("calendar and panel verified", factors, flush=True)
    funds, issuer = study.load_market(), study.distribution.load_distribution()
    if (funds.evidence_sha256 != venue.RECEIPTS or issuer.sha256 != study.PRICE_PROOF
            or list(funds.days[-venue.SAMPLE:]) != list(tape)):
        raise ValueError("different issuer or reference calendar")
    bridge = ExecutionTape(
        {d: ([(p.symbol, p.industry) for p in close.queue],) for d, close in tape.items()},
        funds, venue.fund.bands(funds),
    )
    print("standalone accounts", flush=True)
    sections, first = replay(data, tape, bridge, issuer, panel.SINGLES)
    print("joint accounts", flush=True)
    joint, second = replay(data, tape, bridge, issuer, panel.JOINT)
    for a, b in zip(sections, joint, strict=True):
        if any(a[k] != b[k] for k in legacy.CALENDAR):
            raise ValueError("unpaired sections")
        a["accounts"].extend(b["accounts"])
    controls = legacy.source()["result"]
    for a, b in zip(sections, legacy.periods(controls), strict=True):
        if any(str(a[k]) != str(b[k]) for k in legacy.CALENDAR):
            raise ValueError("legacy account calendar mismatch")
    if (code != identity() or screen.sealed(data) != source
            or sha256(PLAN.read_bytes()).hexdigest() != PLAN_SHA):
        raise ValueError("source, design or implementation changed during replay")
    return dict(
        version=VERSION, research_only=True, automatic_promotion=False, snapshot=131,
        plan_sha256=PLAN_SHA, source=source, code=code, original=legacy.SOURCE,
        issuer=issuer.sha256, fund_receipts=funds.evidence_sha256, factors=factors,
        coverage=breadth(tape), batches=dict(separate=first, joint=second), accounts=sections,
        initial=book.ledger.INITIAL, tariffs={
            "F": asdict(book.NoImpact.tariffs[0]), "base": asdict(book.Account.tariffs[0]),
            "stress": asdict(book.Account.tariffs[1]),
        },
    )


def save(path, result):
    if path.parent != FOLDER or not re.fullmatch(
        r"\d{8}-\d{4}-short-signal-accounts\.json\.gz", path.name,
    ):
        raise ValueError("invalid research destination")
    raw = json.dumps(
        result, default=str, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        sort_keys=True,
    ).encode()
    buf = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(buf) > LIMIT:
        raise ValueError("account receipt too large")
    with path.open("xb") as out:
        out.write(buf)
    if gzip.decompress(path.read_bytes()) != raw:
        raise ValueError("account receipt readback failed")
    print(path, len(buf), sha256(buf).hexdigest(), sha256(raw).hexdigest(), flush=True)


def run(prefix):
    if not re.fullmatch(r"\d{8}-\d{4}", prefix):
        raise ValueError("expected local date and time")
    target = FOLDER / f"{prefix}-short-signal-accounts.json.gz"
    if target.exists():
        raise FileExistsError(target)
    with localcontext(Context(prec=28)):
        save(target, simulate())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True)
    run(parser.parse_args().store)
