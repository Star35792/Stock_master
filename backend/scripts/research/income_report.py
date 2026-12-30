"""Match income books at the same starts, with explicit cost and settlement intersections."""

import argparse
import json
from decimal import Decimal as D, localcontext
from itertools import product

from scripts.research import (
    compare_pure_stock as compare,
    income_breadth as breadth,
    income_contributions as contributions,
    income_study as study,
    income_tables,
)
from scripts.research.income_study import BASE, HOLD, OLD

TESTED = (breadth.FULL, study.selection.NAME, study.holdings.NAME)
DIAGNOSTICS = (
    (HOLD, BASE),
    (breadth.THREE, breadth.EIGHT),
    (breadth.FIVE, breadth.EIGHT),
    (breadth.THREE, breadth.FIVE),
    (breadth.FULL, breadth.FIVE),
    (HOLD, breadth.EIGHT),
)
METRICS = ("total", "cagr", "drawdown", "sharpe", "exposure", "turnover", "friction")
RISK = (
    "mean_count",
    "mean_effective",
    "mean_cash_weight",
    "mean_receivable_weight",
    "peak_symbol_weight",
    "peak_industry_weight",
    "symbol_over_days",
    "industry_over_days",
)


def _validate_note(row, note):
    if "blocked" in row:
        if note is not None:
            raise ValueError("attribution on an interrupted path")
        return
    risk = note["risk"]
    days = risk["held_days"]
    if (
        days != row["observations"] - row["flat_days"]
        or days != row["audit"].get("stock_days", 0)
        or abs(
            D(row["exposure"]) + D(risk["mean_cash_weight"]) + D(risk["mean_receivable_weight"]) - 1
        )
        > D("1e-23")
        or len(note["pending"]) != row["pending"]
        or len(note["rejected"]) + row["trades"] + row["pending"] != row["audit"].get("orders", 0)
    ):
        raise ValueError("unmatched holdings, cash or orders")
    if days:
        count, effective = D(risk["mean_count"]), D(risk["mean_effective"])
        if (
            abs(count * days - row["audit"]["holding_days"]) > D("1e-20")
            or effective < 1
            or effective > count + D("1e-23")
        ):
            raise ValueError("inconsistent stock breadth")
    if row["name"] in (BASE, OLD):
        return
    stocks = note["stocks"]
    if (
        D(row["tax"])
        or row["journal"]["exits"]
        or len(stocks) > breadth.BUDGETS.get(row["name"], compare.orders.DEFAULT_BUDGET).seats
        or compare.costs.holdings_sha256({s: p["shares"] for s, p in stocks.items()})
        != row["holdings_sha256"]
        or sum(p["fills"] for p in stocks.values()) != row["trades"]
        or any(
            sum((D(p[key]) for p in stocks.values()), D()) != D(row[field])
            for key, field in (
                ("dividend", "stock_gross"),
                ("friction", "friction"),
                ("net", "stock_pnl"),
            )
        )
    ):
        raise ValueError("unmatched stock contributions")


def restore(receipt):
    """Reattach the immutable controls without trusting precomputed group summaries."""
    if receipt["contract"] != study.contract():
        raise ValueError("changed income contract")
    source = study.source()
    original = source["result"]
    if receipt["proof"] != source["proof"]:
        raise ValueError("unverified original books")
    compare.costs._batches(original, receipt)
    windows = []
    for before, paths, new in zip(
        study.periods(original), source["paths"], receipt["periods"], strict=True
    ):
        if before["calendar_sha256"] != new["calendar_sha256"]:
            raise ValueError("changed income calendar")
        section = {k: before[k] for k in study.CALENDAR}
        section["accounts"] = before["accounts"] + new["accounts"]
        study._check_group(section, paths + new["paths"], before, paths)
        checked = []
        for row, note in zip(section["accounts"], new["notes"], strict=True):
            _validate_note(row, note)
            checked.append(dict(row, observation=note))
        section["accounts"] = checked
        windows.append(section)
    result = dict(
        original,
        names=list(study.NAMES),
        continuous=windows[0],
        windows=windows[1:],
        batches=receipt["batches"],
        plan=study.PLAN,
        version=study.VERSION,
        automatic_promotion=False,
    )
    compare._check_scenario(windows, None)
    return result


def _levels(grid, rows, extra, stress):
    stats = compare._group(grid, extra, stress)
    notes = [r["observation"] for r in rows.values() if "blocked" not in r]
    stats["risk"] = {
        k: compare.pairs._median([D(n["risk"][k]) for n in notes if n["risk"][k] is not None])
        for k in RISK
    }
    stats["unknown_industry_days"] = sum(n["risk"]["unknown_industry_days"] for n in notes)
    stats["rejected"] = sum(len(n["rejected"]) for n in notes)
    stats["pending"] = sum(len(n["pending"]) for n in notes)
    stats["trades"] = sum(r["trades"] for r in rows.values() if "blocked" not in r)
    stats["orders"] = stats["trades"] + stats["pending"] + stats["rejected"]
    return stats


def _details(layer, left, right):
    deltas = {}
    for i in layer["offsets"]:
        a, b = left[i], right[i]
        values = {
            k: D(a[k]) - D(b[k]) if a[k] is not None and b[k] is not None else None for k in METRICS
        }
        if a["name"] != BASE and b["name"] != BASE:
            split = contributions.split(a["observation"]["stocks"], b["observation"]["stocks"])
            if split["delta"] != values["total"] * compare.account.INITIAL:
                raise ValueError("paired stock contributions diverged from net equity")
            values["attribution"] = split
        deltas[i] = values
    return dict(
        supplemental=layer["supplemental"],
        stress=layer["stress"],
        paired=layer["paired"],
        sharpe_paired=layer["sharpe_paired"],
        triple=layer["triple"],
        triple_offsets=layer["triple_offsets"],
        worst=layer["worst_drawdown"],
        control_worst=layer["baseline_worst_drawdown"],
        delta={k: layer[f"median_{k}_delta"] for k in METRICS},
        offsets=deltas,
    )


def _period(window, rows, name, ref, interval):
    complete = all(f["candidate"] <= f["baseline"] for f in window["blocked"])
    layers = []
    for layer in window["by_settlement"]:
        key = interval, layer["supplemental"], layer["stress"]
        layers.append(_details(layer, rows[name, *key], rows[ref, *key]))
    return dict(
        start=window["start"],
        end=window["end"],
        layers=layers,
        common_triple=window["common_triple_offsets"],
        comparable=window["common_sharpe_offsets"],
        completion_ok=complete,
        passed=complete and window["meets_three"],
    )


def _stability(periods):
    if len(periods) != 7:
        raise ValueError("expected one continuous and six reset periods")
    continuous, *windows = periods
    passed = [i for i, w in enumerate(windows, 1) if w["passed"]]
    floors = []
    for index in range(4):
        changes = [w["layers"][index]["delta"]["total"] for w in windows]
        floors.append(None if None in changes else (sum(changes) - max(changes)) / 5)
    return dict(
        continuous=continuous,
        windows=windows,
        stable=passed,
        leave_one_out_floor=floors,
        passed=continuous["passed"]
        and len(passed) >= 4
        and all(value is not None and value > 0 for value in floors),
    )


def _compare(result, grids, books, name, ref, interval):
    analysis = compare._compare(result, grids, name, ref, interval)
    periods = [
        _period(summary, rows, name, ref, interval)
        for summary, rows in zip(study.periods(analysis), books, strict=True)
    ]
    return dict(name=name, reference=ref, interval=interval, **_stability(periods))


def summarize(receipt):
    """No pooling of starts across either settlement, clock or calendar window."""
    with localcontext(prec=256):
        result = restore(receipt)
        windows = study.periods(result)
        grids = [compare._index(w, result["names"]) for w in windows]
        books, levels = [], []
        for w, grid in zip(windows, grids, strict=True):
            rows = {k: {} for k in grid}
            for r in w["accounts"]:
                key = r["name"], r["interval"], r["supplemental"], r["stress"]
                rows[key][r["offset"]] = r
            books.append(rows)
            levels.append(
                [
                    dict(name=k[0], interval=k[1], **_levels(group, rows[k], k[2], k[3]))
                    for k, group in grid.items()
                ]
            )
        pairs = (*product(TESTED, (BASE, HOLD)), *DIAGNOSTICS)
        contrasts = [
            _compare(result, grids, books, name, ref, interval)
            for interval in (60, 20)
            for name, ref in pairs
        ]
        primary = {
            (r["name"], r["reference"]): r["passed"] for r in contrasts if r["interval"] == 60
        }
        decisions = {n: primary[n, BASE] and primary[n, HOLD] for n in TESTED}
        return dict(
            contract=receipt["contract"],
            body_sha256=study.digest(receipt),
            levels=levels,
            contrasts=contrasts,
            decisions=decisions,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--replay", action="store_true", help="read the frozen DuckLake snapshot")
    source.add_argument("--read", nargs=2, metavar=("STAMP", "PACKED_SHA256"))
    parser.add_argument("--store", help="persist a verified replay under local yyyyMMdd-HHmm")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--detail", action="store_true", help="full paired evidence as JSON")
    output.add_argument("--tables", action="store_true", help="60-day study tables as Markdown")
    args = parser.parse_args()
    if args.store is not None:
        if not args.replay:
            parser.error("--store requires --replay")
        study.receipt_path(args.store)
    receipt = study.run() if args.replay else study.read(*args.read)
    report = summarize(receipt)
    if not args.detail and not args.tables:
        report = {k: report[k] for k in ("contract", "body_sha256", "decisions")}
    if args.store:
        report["packed_sha256"] = study.store(args.store, receipt)
    elif args.read:
        report["packed_sha256"] = args.read[1]
    if args.tables:
        print(income_tables.render(report))
    else:
        print(json.dumps(study.encoded(report), ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
