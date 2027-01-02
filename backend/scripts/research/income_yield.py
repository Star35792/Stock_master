"""Frozen stock-only H attribution and dividend-rank ablation. No live data or orders."""

import argparse
import gzip
import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date
from decimal import Context, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path
from statistics import mean, median
from types import SimpleNamespace

import duckdb

from scripts.research import (
    income_study as study,
    main_board_price_panel as panel,
    main_board_price_queues as ranks,
)
from scripts.research.mixed_candidate_queue import Pick

PLAN = "20261230-2113-income-yield-plan.md"
PLAN_SHA = "8a1691eeda4da51cf5eadf404bd9d6b7650ed5f3a851fce010ef51437cc3bc66"
READY = "c947a565267ead7145f2bddd1acf8051176220ea3b6aa975a63f1663d2c2c2fc"
engine = study.audit.study
venue = engine.venue
lake = study.lake_market
digest = panel.digest


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def verify():
    plan = Path("../aiDoc/research") / PLAN
    require(sha256(plan.read_text(encoding="utf8").encode()).hexdigest() == PLAN_SHA, "plan")
    require(lake.src.sha(lake.src.ROOT / "READY.json") == READY, "unsealed catalog")
    require(lake.verify_ready()["snapshot"] == study.SNAPSHOT == 131, "snapshot")


@contextmanager
def sealed():
    """Historical generation only. The live release is newer and is never attached."""
    require(lake._active.get() is None, "nested snapshot")
    verify()
    token = lake._active.set(study.SNAPSHOT)
    try:
        yield
        verify()
    finally:
        lake._active.reset(token)


def history():
    engine.verify_plan()
    read = venue.w.original.risk.read_archive
    ranks_source = venue.paired.original
    archive = read((study.audit.FOLDER / venue.ARCHIVE).read_bytes(), venue.SHA256)
    ref = read((study.audit.FOLDER / ranks_source.ARCHIVE).read_bytes(), ranks_source.SHA256)
    days = [date.fromisoformat(t[0]) for t in archive["tape"]]
    require(days == sorted(set(days)) and len(days) == 2210, "calendar length")
    require(digest(days) == archive["calendar_sha256"] == ref["calendar_sha256"], "calendar")
    require(digest(archive["reports"]) == panel.REPORTS_SHA, "selection sources")
    require(archive["release"] == panel.ref.RELEASE == lake.src.TAG, "market generation")
    require(digest(archive["tape"]) == archive["tape_sha256"], "opportunity tape")
    require(archive["ranks_sha256"] == ranks_source.SHA256, "rank source")
    require(digest(study.source()["result"]["data"]) == panel.INPUT_SHA, "baseline data")
    # No fund quotes, signals or balances. Only the ledger calendar and reserved tickers.
    funds = SimpleNamespace(days=days, listings=venue.fund.INDUSTRIES, suspended=(), events={})
    return SimpleNamespace(
        days=days,
        tape={d: (r, k) for d, (_, r, k) in zip(days, archive["tape"], strict=True)},
        reference=ref,
        reports=archive["reports"],
        store=panel.replay.WarmLayerStore(),
        funds=funds,
        limits={},
    )


def shortlist(pool):
    """One change before the cutoff. Preserve the pool, tie-breaking and momentum gate."""
    low = ranks.twice_ranks({s: v.volatility for s, v in pool.items()})
    high = ranks.twice_ranks({s: v.liquidity.copy_negate() for s, v in pool.items()})
    paid = ranks.twice_ranks(
        {s: -v.yield_score for s, v in pool.items() if v.yield_score is not None}
    )
    last = 2 * (len(pool) - 1)
    n = {s: low[s] + high[s] for s in pool}
    h = {s: n[s] + paid.get(s, last) for s in pool}

    def pick(score):
        return tuple(
            Pick(s, pool[s].industry, pool[s].z, "income")
            for s in sorted(pool, key=lambda k: (score[k], k))[:16]
            if pool[s].momentum_60 > 0
        )

    queues = {"H": pick(h), "N": pick(n)}
    evidence = {
        p.symbol: (p.industry, low[p.symbol], high[p.symbol], last, paid.get(p.symbol))
        for q in queues.values()
        for p in q
    }
    return queues, evidence


def segment(h, label):
    """Use the same historical panel, eligibility and ex-date cash ledger as H."""
    require(lake._active.get() == study.SNAPSHOT, "no snapshot")
    ref = panel.ref
    period = ref.PERIODS[label]
    lo = h.days.index(period.start)
    days = h.days[lo : lo + period.sessions]
    sources = h.reports[label]["sources"]
    first = h.days[-venue.SAMPLE]
    with duckdb.connect(
        config={"threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B"}
    ) as con:
        panel.replay.prepare_market(con, h.store, ref.RELEASE, period.history, period.end)
        universe = panel.scope.catalog(con)
        require(universe.sha256 == panel.ranks.CATALOG == sources["catalog"], "catalog")
        require(ref.period_days(con, period) == h.days[lo - ref.TRAIN : lo] + days, "warm-up")
        require(
            panel.replay.control_digest(con, period.history, period.end)
            == h.reference["periods"][label]["control_sha256"],
            "control",
        )
        panel.scope.verify_days(con, days)
        starts, stops, industries = panel.original._industries(con, days)
        events, actions = panel.original._dividends(con, days, universe)
        require((industries, actions) == (sources["industries"], sources["actions"]), "events")
        income = panel.original._Income(events)
        ref.build_history(con, break_ambiguous_actions=True, ordered_market=False)
        labels = {}
        sections = panel._sections(con, days)
        for i, (expected, (day, rows)) in enumerate(zip(days, sections, strict=True)):
            require(day == expected, "panel date")
            for s in stops[i]:
                labels.pop(s)
            for s, label_at_close in starts[i]:
                require(s not in labels, "industry overlap")
                labels[s] = label_at_close
            if day < first:
                continue
            captured = []
            selected, *_ = panel.ranks.rank_day(
                day,
                universe,
                (r[:6] for r in rows),
                observe=lambda d, eligible, risks, names, out=captured: out.append(
                    (eligible, risks)
                ),
            )
            stocks = tuple(
                panel._expand(
                    *captured[0], {r[0]: r[6:10] for r in rows}, labels, income.as_of(day)
                )
            )
            panel._match(h.tape[day], selected, stocks)
            pool, _ = ranks._pool(stocks)
            queues, evidence = shortlist(pool)
            yield day, queues, evidence
            if i % 60 == 0:
                print("ranked", label, day, flush=True)


def selections(h):
    menus, evidence = {}, {}
    for label in panel.ranks.study.PERIODS:
        if panel.ref.PERIODS[label].end >= h.days[-venue.SAMPLE]:
            for d, queues, details in segment(h, label):
                menus[d], evidence[d] = queues, details
    require(list(menus) == h.days[-venue.SAMPLE :], "missing signal days")
    return menus, evidence


def accounts(h):
    return {
        (arm, key.supplemental, key.stress, key.offset): study.Book(
            key, h.funds, observations=defaultdict(dict)
        )
        for key in engine.settings((study.HOLD,))
        if key.interval == 60
        for arm in ("H", "N")
    }


def reference():
    original = study.source()
    notes = study.read(*study.BREADTH_REFERENCE)
    require(
        original["result"]["costs"] == study.encoded([m.contract() for m in engine.orders.HUAXIN]),
        "tariff mismatch",
    )
    periods = []
    for result, chains, obs in zip(
        study.periods(original["result"]),
        original["paths"],
        notes["periods"],
        strict=True,
    ):
        require(result["calendar_sha256"] == obs["calendar_sha256"], "calendar mismatch")
        controls = {}
        for i, row in enumerate(result["accounts"]):
            if row["name"] != study.HOLD or row["interval"] != 60:
                continue
            key = row["supplemental"], row["stress"], row["offset"]
            controls[key] = (row, chains[i], obs["notes"][i])
        require(len(controls) == 80, "missing H controls")
        periods.append(controls)
    require(len(periods) == 7, "missing reset")
    return periods


def collect(books, days, controls, evidence):
    rows = []
    for (arm, supplemental, stress, offset), book in books.items():
        result = book.outcome(days)
        obs = book.observations[str(days[0]), str(days[-1])][book.setup]
        row = study.encoded(result)
        proof = [row.pop("closes"), row.pop("path_sha256")]
        trades = {}
        for d, _, s, *_ in book.fills:
            require(s not in trades and s not in venue.fund.INDUSTRIES, "non-stock or refill")
            trades[s] = (str(d), *evidence[d][s])
        item = dict(arm=arm, supplemental=supplemental, stress=stress, offset=offset, trades=trades)
        if arm == "H":
            prior, path, note = controls[supplemental, stress, offset]
            require(proof == path, f"H daily path drift {days[0]} {book.setup}")
            require(row == {k: v for k, v in prior.items() if k != "trace"}, "H outcome drift")
            require(study.encoded(obs) == note, "H attribution drift")
        else:
            item.update(
                path=proof,
                result={k: v for k, v in row.items() if k != "name"},
                stocks=obs["stocks"] if obs else None,
                log=book.log,
            )
        rows.append(item)
    require(len(rows) == 160, "missing arm")
    return dict(start=str(days[0]), end=str(days[-1]), rows=rows)


def replay(h, menus, evidence):
    require(lake._active.get() == study.SNAPSHOT, "no snapshot")
    controls = reference()
    days = h.days[-venue.SAMPLE :]
    require(list(menus) == list(evidence) == days, "signal mismatch")
    permanent, rolling = accounts(h), {}
    periods, batches = [], []
    i = 0

    def required():
        return set().union(
            *(b.required() for books in (permanent, rolling) for b in books.values())
        )

    for batch in venue.batches(h, required, start=days[0], extra_stocks=menus):
        batches.append(batch.proof)
        for d in batch.days:
            require(d == days[i], "missing session")
            if i % engine.BLOCK == 0:
                rolling = accounts(h)
            market = batch.day(d)
            # The live 603883 issuer overlay is outside the historical catalog.
            if d == venue.stocks.EX_DATE:
                require(venue.stocks.SYMBOL not in required(), "issuer overlay needed")
            decisions = {
                arm: {study.HOLD: SimpleNamespace(day=d, close={"income": picks})}
                for arm, picks in engine._eligible(market, menus[d]).items()
            }
            for group in permanent, rolling:
                for (arm, *_), book in group.items():
                    book.step(market, decisions[arm])
            i += 1
            if i % engine.BLOCK == 0:
                periods.append(
                    collect(
                        rolling, days[i - engine.BLOCK : i], controls[i // engine.BLOCK], evidence
                    )
                )
                rolling = {}
        print("account closes", i, "verified resets", len(periods), flush=True)
    require(i == 1440 and len(periods) == 6, "incomplete execution")
    periods.insert(0, collect(permanent, days, controls[0], evidence))
    return study.encoded(
        dict(
            research_only=True,
            automatic_promotion=False,
            pit_verified=False,
            tradability_verified=False,
            survivorship_bias_resolved=False,
            plan=PLAN_SHA,
            snapshot=study.SNAPSHOT,
            ready=READY,
            source=study.SOURCE[1],
            notes=study.BREADTH_REFERENCE[1],
            market=digest(batches),
            selections=digest([(d, menus[d], evidence[d]) for d in days]),
            changed=sum(q["H"] != q["N"] for q in menus.values()),
            periods=periods,
        )
    )


def save(receipt, path):
    payload = json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    packed = gzip.compress(payload, mtime=0)
    require(len(packed) < 4_000_000, "oversize")
    if not path.exists():
        with path.open("xb") as target:
            target.write(packed)
    require(gzip.decompress(path.read_bytes()) == payload, "receipt mismatch")
    print("receipt", path, lake.src.sha(path), len(packed))


LAYERS = ((False, False), (False, True), (True, False), (True, True))
METRICS = ("total", "cagr", "drawdown", "sharpe", "turnover", "friction", "stock_exposure")


def pair(rows):
    """Require the same offsets for all four layers, including worst drawdowns."""
    valid = []
    for offset in engine.pairs.OFFSETS:
        group = [rows[arm, a, b, offset] for arm in ("H", "N") for a, b in LAYERS]
        if all("blocked" not in r and all(r[k] is not None for k in METRICS) for r in group):
            valid.append(offset)
    joint = set(valid)
    passed = len(valid) >= 18
    layers = []
    for a, b in LAYERS:
        if not valid:
            break
        values = [[rows[arm, a, b, o] for o in valid] for arm in ("H", "N")]
        diffs = [{k: D(h[k]) - D(n[k]) for k in METRICS} for h, n in zip(*values, strict=True)]
        improved = [
            o
            for o, d in zip(valid, diffs, strict=True)
            if d["total"] > 0 and d["drawdown"] > 0 and d["sharpe"] > 0
        ]
        joint.intersection_update(improved)
        worst = [min(D(r["drawdown"]) for r in group) for group in values]
        centres = [
            {k: median(D(r[k]) for r in group) for k in METRICS} for group in (*values, diffs)
        ]
        passed &= worst[0] >= worst[1] and all(centres[-1][k] > 0 for k in METRICS[:4])
        layers.append(
            dict(
                h=centres[0],
                n=centres[1],
                delta=centres[2],
                worst=worst,
                improved=improved,
                gains=sum(d["total"] > 0 for d in diffs),
                losses=sum(d["total"] < 0 for d in diffs),
            )
        )
    return dict(valid=valid, joint=sorted(joint), layers=layers, passed=passed and len(joint) >= 11)


def matched(h, n):
    """Predeclared within-account matching. Only compare otherwise unshared securities."""
    edges = []
    for s in h.keys() - n.keys():
        d, industry, v, a, last, _ = h[s]
        if not last or industry == ranks.UNKNOWN:
            continue
        for t in n.keys() - h.keys():
            e, sector, w, b, end, _ = n[t]
            if d != e or sector != industry:
                continue
            require(last == end, "different rank denominators")
            dv, da = abs(v - w), abs(a - b)
            if 10 * max(dv, da) <= last:
                edges.append((dv + da, s, t))
    used = set()
    for _, s, t in sorted(edges):
        if s not in used and t not in used:
            used.update((s, t))
            yield h[s][0], s, t


def attribution(valid, trades, stocks):
    counts = Counter()
    events = defaultdict(list)
    totals = {arm: Counter() for arm in ("H", "N")}
    for o in valid:
        for arm in totals:
            lots = stocks[arm, o]
            require(lots.keys() == trades[arm, o].keys(), "missing fill evidence")
            for s, item in lots.items():
                for k in ("price_pnl", "dividend", "friction", "amount", "net"):
                    totals[arm][k] += D(item[k])
                counts[arm + "_buys"] += 1
                if trades[arm, o][s][-1] is None:
                    counts[arm + "_unranked"] += 1
                    totals[arm]["unranked_net"] += D(item["net"])
        counts["common"] += len(stocks["H", o].keys() & stocks["N", o].keys())
        for d, s, t in matched(trades["H", o], trades["N", o]):
            a, b = stocks["H", o][s], stocks["N", o][t]
            events[d, s, t].append(D(a["net"]) / D(a["amount"]) - D(b["net"]) / D(b["amount"]))
    return dict(
        totals=totals, counts=counts, events=[(*key, median(events[key])) for key in sorted(events)]
    )


def analyze(period, controls):
    rows, trades, stocks = {}, {}, {}
    blocked, missing = [], []
    for item in period["rows"]:
        arm, a, b, o = (item[k] for k in ("arm", "supplemental", "stress", "offset"))
        if arm == "H":
            row, _, notes = controls[a, b, o]
            lots = notes and notes["stocks"]
        else:
            row, lots = item["result"], item["stocks"]
        key = (arm, a, b, o)
        require(key not in rows, "duplicate account")
        rows[key] = row
        if "blocked" in row:
            blocked.append((*key, row["blocked"]))
        elif any(row[k] is None for k in METRICS):
            missing.append(key)
        if not a and not b:
            stocks[arm, o] = lots
            trades[arm, o] = item["trades"]
    require(len(rows) == 160, "wrong period size")
    result = pair(rows)
    result.update(
        start=period["start"],
        blocked=blocked,
        missing=missing,
        attribution=attribution(result["valid"], trades, stocks),
    )
    return result


def report(receipt):
    require(
        receipt["plan"] == PLAN_SHA
        and receipt["ready"] == READY
        and receipt["source"] == study.SOURCE[1]
        and receipt["notes"] == study.BREADTH_REFERENCE[1],
        "wrong reference",
    )
    periods = [analyze(p, ref) for p, ref in zip(receipt["periods"], reference(), strict=True)]
    resets = periods[1:]
    leave_one = (
        [
            [
                mean(p["layers"][i]["delta"]["total"] for p in resets if p is not drop)
                for i in range(4)
            ]
            for drop in resets
        ]
        if all(p["layers"] for p in resets)
        else []
    )
    passed = (
        periods[0]["passed"]
        and sum(p["passed"] for p in resets) >= 4
        and bool(leave_one)
        and min(map(min, leave_one)) > 0
    )
    return dict(
        research_only=True,
        passed=passed,
        changed=receipt["changed"],
        periods=periods,
        leave_one=leave_one,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read", metavar="SHA256")
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    path = args.receipt
    require(
        path.resolve().parent == study.audit.FOLDER.resolve()
        and path.name.endswith("-income-yield.json.gz"),
        "use data/backtests",
    )
    with localcontext(Context(prec=28)):
        if args.read:
            require(lake.src.sha(path) == args.read, "wrong receipt digest")
            receipt = json.loads(gzip.decompress(path.read_bytes()))
        else:
            with sealed():
                h = history()
                receipt = replay(h, *selections(h))
            save(receipt, path)
        print(json.dumps(report(receipt), default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
