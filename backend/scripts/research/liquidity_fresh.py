"""One preregistered change to L entry. Historical short-term stock accounts only."""

import gzip
import json
import re
import sys
from collections import Counter, deque
from decimal import Context, Decimal as D, localcontext
from itertools import product
from pathlib import Path
from types import SimpleNamespace

from scripts.research import liquidity_replay as sim, liquidity_stability as stability

run, pairs = sim.run, sim.pairs
PLAN = "20261230-2151-liquidity-fresh-plan.md"
PLAN_SHA = "5ae940afc78fa1e209d4ad54fa73f09ac04471967172d324e38dd1d08032410d"
ANCHORS = ("L",)
ARMS = ("T", "Q")
NAMES = ANCHORS + ARMS
WINDOW = 5


def require(ok, message):
    if not ok:
        raise ValueError(message)


def guard():
    registration = sim.registration(sys.modules[__name__])
    registration["code"]["liquidity_stability.py"] = sim.sha(stability.__file__)
    return registration


def signals(tape):
    """Use the previous five *market* closes, including days with no L candidates."""
    history = deque(maxlen=WINDOW)
    totals = Counter()
    frames = {}
    signature = []
    for day, close in tape.items():
        raw = close.candidates("L")
        names = {p.symbol for p in raw}
        require(day == close.day and len(raw) == len(names), "duplicate or misdated queue")
        seen = set().union(*history) if len(history) == WINDOW else set()
        fresh = tuple(p for p in raw if p.symbol not in seen)
        equal = raw[: len(fresh)]
        history.append(names)
        frames[day] = {
            name: sim.ex.Frame(day, name, q, close.evidence, close.trend)
            for name, q in (("L", raw), ("T", fresh), ("Q", equal))
        }
        signature.append((day, raw, fresh, equal))
        totals.update(
            original=len(raw),
            kept=len(fresh),
            empty_l=not raw,
            empty_t=not fresh,
            differing=fresh != equal,
            shared=len({p.symbol for p in fresh} & {p.symbol for p in equal}),
        )
    require(list(tape) == sorted(tape), "out-of-order days")
    return frames, dict(counts=totals, digest=sim.ex.digest(signature))


def replay(data, frames, original, width):
    days = list(frames)
    # The account is pure stock. The fund ledger needs only the calendar and reserved names.
    calendar = SimpleNamespace(
        days=days, listings=run.venue.fund.INDUSTRIES, suspended=(), events={}
    )
    symbols = {d: ([(p.symbol, p.industry) for p in row["L"].queue],) for d, row in frames.items()}
    bridge = run.ExecutionTape(symbols, calendar, {})
    full = list(sim.books(NAMES, calendar, days, ARMS))
    active, windows = [], []
    design = sys.modules[__name__]

    def needed(lo):
        if lo % run.BLOCK == 0:
            active[:] = full + list(sim.books(NAMES, calendar, days[lo : lo + run.BLOCK], ()))
        return {s for _, a, _ in active for s in a.required()}

    # Do not read the live issuer overlay. Fail if a book would actually require it.
    for lo, batch_days, batch in sim.batches(data, bridge, None, days, needed, width):
        for day in batch_days:
            market = batch.day(day)
            for _, account, _ in active:
                if day == run.venue.stocks.EX_DATE:
                    require(run.venue.stocks.SYMBOL not in account.required(), "issuer terms")
                account.step(market, frames[day][account.setup.name])
        if (lo + width) % run.BLOCK == 0:
            index = lo // run.BLOCK + 1
            end = index * run.BLOCK
            windows.append(
                sim.finish(
                    active[len(full) :],
                    days[end - run.BLOCK : end],
                    design,
                    original["accounts"][index],
                )
            )
            print("verified reset", index, "batch width", width, flush=True)
    require(len(windows) == 6, "missing period")
    continuous = sim.finish(full, days, design, original["accounts"][0])
    return [continuous, *windows]


def outcome(periods, parent):
    main = pairs.gate(periods[0], "T", parent)
    reasons = list(main["reasons"])
    stability_checks = {}
    for sup in (False, True):
        free = pairs.pair(periods[0], "T", parent, sup, "F")["total"]
        base = stability.gains(periods, "T", parent, sup, "base")
        stability_checks["supplemental" if sup else "strict"] = dict(free=free, **base)
        if free is None or free < 0:
            reasons.append("no_impact")
        if base["positive_windows"] < 4 or base["positive_phases"] < 4:
            reasons.append("stability")
    for rows in periods:
        if any(
            not pairs.valid(r) or r.get("sharpe") is None
            for (name, *_), r in rows.items()
            if name in ("T", parent)
        ):
            reasons.append("incomplete")
    return dict(
        passed=not reasons, gate=main, reasons=sorted(set(reasons)), stability=stability_checks
    )


def review(receipt, original):
    require(
        receipt["research_only"] is True
        and receipt["automatic_promotion"] is False
        and receipt["source"] == original["source"]
        and receipt["snapshot"] == 131
        and receipt["signature"] == guard()
        and receipt["reference"] == list(sim.ORIGINAL)
        and receipt["signals"] == original["factors"]["signals"],
        "not the sealed trial",
    )
    periods = []
    for part, prior in zip(receipt["accounts"], original["accounts"], strict=True):
        require(all(part[k] == prior[k] for k in run.legacy.CALENDAR), "calendar")
        anchors = {sim.key(r): sim.comparable(r) for r in prior["accounts"] if r["name"] == "L"}
        require(
            part["matched"] == len(anchors) == 120
            and part["anchors_sha256"] == sim.ex.digest([anchors[k] for k in sorted(anchors)]),
            "anchor mismatch",
        )
        rows = {k: pairs.annotate(r) for k, r in anchors.items()}
        for row in part["accounts"]:
            key = sim.key(row)
            require(key not in rows, "duplicate row")
            rows[key] = pairs.annotate(row)
            if pairs.valid(row):
                a = row["audit"]
                require(
                    row["completed_closes"] == part["sessions"]
                    and not D(row["pending_tax"])
                    and row["trades"] == 2 * a.get("bought", 0) == 2 * sum(row["exits"].values())
                    and a.get("orders", 0)
                    == row["trades"] + a["rejected_buys"] + a["rejected_sales"]
                    and a.get("max_days", 0) <= 31,
                    "unbalanced account",
                )
            if "trace" in row:
                sim.check.examine(row)
        require(
            set(rows) == set(product(NAMES, (False, True), sim.book.FEES, run.OFFSETS)),
            "account grid",
        )
        periods.append(rows)
    checks = {n: outcome(periods, n) for n in ("L", "Q")}
    return periods, dict(
        checks=checks,
        passed=all(v["passed"] for v in checks.values()),
        attribution={
            f: stability.effect(periods[0], "T", "Q", "L", False, f) for f in sim.book.FEES
        },
    )


def read(path, checksum):
    require(path.stat().st_size <= run.LIMIT and sim.sha(path) == checksum, "receipt checksum")
    return review(json.loads(gzip.decompress(path.read_bytes())), sim.original()[0])


def execute(prefix, data, tape, facts, original):
    require(re.fullmatch(r"[0-9]{8}-[0-9]{4}", prefix), "timestamp")
    path = run.FOLDER / f"{prefix}-liquidity-fresh-accounts.json.gz"
    version = guard()
    run.study.verify_plan()
    require(
        sim.screen.sealed(data) == original["source"]
        and sim.encode(facts) == sim.encode(original["factors"])
        and run.breadth(tape) == original["coverage"],
        "unverified inputs",
    )
    frames, stats = signals(tape)
    first = replay(data, frames, original, 60)
    second = replay(data, frames, original, 48)
    require(sim.encode(first) == sim.encode(second), "batch drift")
    require(
        version == guard()
        and sim.screen.sealed(data) == original["source"]
        and signals(tape)[1] == stats,
        "changed experiment",
    )
    receipt = dict(
        research_only=True,
        automatic_promotion=False,
        snapshot=131,
        signature=version,
        source=original["source"],
        reference=sim.ORIGINAL,
        signals=facts["signals"],
        selection=stats,
        accounts=first,
    )
    payload = sim.encode(receipt)
    _, summary = review(json.loads(payload), original)
    blob = gzip.compress(payload, mtime=0)
    require(len(blob) <= run.LIMIT, "oversized receipt")
    if not path.exists():
        with path.open("xb") as output:
            output.write(blob)
    require(gzip.decompress(path.read_bytes()) == payload, "different receipt")
    print(path, sim.sha(path), len(blob), stats, summary, flush=True)


def main(prefix):
    with localcontext(Context(prec=28)):
        guard()
        data = Path("data").resolve(strict=True)
        original = sim.original()[0]
        require(sim.screen.sealed(data) == original["source"], "snapshot")
        execute(prefix, data, *run.panel.build(data), original)


if __name__ == "__main__":
    main(sys.argv[1])
