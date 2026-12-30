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
from scripts.research.income_decisions import demand, panel, risk as risk_exit
from scripts.research.income_relative import beta, payout
from scripts.research.income_sequence import lowvol, opportunity
from scripts.research.income_sizing import resize
from scripts.research.income_structure import rules as structure
from scripts.research.income_study import BASE, HOLD, OLD
from scripts.research.income_value_decisions import impact, valuation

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
INDUSTRY_METRICS = (
    "mean_industries",
    "mean_effective_industries",
    "repeated_industry_days",
    "redundant_stock_days",
)


def _validate_industry(row, note):
    sector, risk = note["industry"], note["risk"]
    days, repeated = risk["held_days"], sector["repeated_industry_days"]
    redundant = sector["redundant_stock_days"]
    if (
        sector["held_days"] != days
        or sector["unknown_industry_days"] != risk["unknown_industry_days"]
        or not 0 <= repeated <= days
        or not repeated <= redundant <= (compare.orders.SEATS - 1) * repeated
    ):
        raise ValueError("inconsistent industry coverage")
    if days:
        count, effective = D(sector["mean_industries"]), D(sector["mean_effective_industries"])
        if (
            abs(count * days + redundant - row["audit"]["holding_days"]) > D("1e-20")
            or effective < 1
            or effective > min(count, D(risk["mean_effective"])) + D("1e-23")
        ):
            raise ValueError("inconsistent industry breadth")
    elif sector["mean_industries"] is not None or sector["mean_effective_industries"] is not None:
        raise ValueError("industry average without holdings")
    if row["name"] in study.INDUSTRY.arms:
        counts = row["audit"]
        first = counts.get("industry_first_targets", 0)
        extra = counts.get("industry_repeat_targets", 0)
        if (
            min(first, extra) < 0
            or first + extra != counts.get("orders", 0)
            or row["name"] == study.industry.UNIQUE
            and extra
        ):
            raise ValueError("unreconciled industry targets")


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
    if row["name"] in (BASE, OLD, panel.SCHEDULED):
        return
    stocks = note["stocks"]
    rotating = row["name"] in study.ROTATING
    if row["name"] in valuation.ARMS:
        journal = row["journal"]
        unvalued = {tuple(item) for item in journal["unvalued"]}
        if (
            len(unvalued) != len(journal["unvalued"])
            or len(unvalued) != row["audit"].get("unvalued_entries", 0)
            or not unvalued <= {(d, s) for d, _, s, *_ in journal["entries"]}
        ):
            raise ValueError("unmatched unvalued purchase")
    held = {s: p["shares"] for s, p in stocks.items() if p["shares"] or not rotating}
    if rotating:
        journal, a = row["journal"], row["audit"]
        if row["name"] in resize.ARMS:
            study.sizing.validate_trades(row, stocks)
        if (
            sum((D(p["tax"]) for p in stocks.values()), D()) != D(row["tax"])
            or len(journal["exits"]) != a.get("exit_signals", 0)
            or (
                row["name"] == risk_exit.NAME and len(journal["anchors"]) != len(journal["entries"])
            )
            or len(journal["entries"]) != len(held) + a.get("exit_fills", 0)
            or any(
                p["bought"] + p["grants"] - p["sold"] != p["shares"]
                or D(p["price_pnl"]) + D(p["dividend"]) - D(p["tax"]) - D(p["friction"])
                != D(p["net"])
                for p in stocks.values()
            )
        ):
            raise ValueError("inconsistent risk exit, tax or inventory")
    if (
        (not rotating and (D(row["tax"]) or row["journal"]["exits"]))
        or len(held) > breadth.BUDGETS.get(row["name"], compare.orders.DEFAULT_BUDGET).seats
        or compare.costs.holdings_sha256(held) != row["holdings_sha256"]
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
    seal = receipt["contract"]
    design = next(
        (d for d in study.registered() if seal.get("version") == d.version),
        None,
    )
    if design is None or seal != study.contract(design):
        raise ValueError("changed income contract")
    if design.signals:
        design.signals.validate_proof(receipt["signals"])
    elif "signals" in receipt:
        raise ValueError("unexpected additional signals")
    source = study.source()
    original = source["result"]
    if receipt["proof"] != source["proof"]:
        raise ValueError("unverified original books")
    compare.costs._batches(original, receipt)
    windows = []
    for before, paths, new, prior in zip(
        study.periods(original),
        source["paths"],
        receipt["periods"],
        study.control_notes(design),
        strict=True,
    ):
        if before["calendar_sha256"] != new["calendar_sha256"]:
            raise ValueError("changed income calendar")
        section = {k: before[k] for k in study.CALENDAR}
        section["accounts"] = before["accounts"] + new["accounts"]
        study._check_group(section, paths + new["paths"], before, paths, design)
        notes = study.restore_notes(new, prior, len(paths), design)
        checked = []
        for row, note in zip(section["accounts"], notes, strict=True):
            _validate_note(row, note)
            if design is study.INDUSTRY and note is not None:
                _validate_industry(row, note)
            checked.append(dict(row, observation=note))
        section["accounts"] = checked
        windows.append(section)
    result = dict(
        original,
        names=list(design.names),
        continuous=windows[0],
        windows=windows[1:],
        batches=receipt["batches"],
        plan=design.plan,
        version=design.version,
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
    if notes and "industry" in notes[0]:
        stats["industry"] = {
            k: compare.pairs._median(
                [D(n["industry"][k]) for n in notes if n["industry"][k] is not None]
            )
            for k in INDUSTRY_METRICS
        }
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
        if not {a["name"], b["name"]} & {BASE, panel.SCHEDULED}:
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


def _comparisons(version):
    """Required comparisons determine the decision. Diagnostics can never replace them."""
    additional = {}
    if version == study.BREADTH.version:
        tested, diagnostics = TESTED, DIAGNOSTICS
    elif version == study.INDUSTRY.version:
        tested = study.INDUSTRY.arms
        diagnostics = ((HOLD, BASE), (study.industry.UNIQUE, study.industry.PRIORITY))
    elif version == study.MULTIFACTOR.version:
        tested = (panel.NAME, demand.NAME, risk_exit.NAME)
        additional = {panel.NAME: (panel.CONTROL,), demand.NAME: (demand.MATCHED,)}
        diagnostics = (
            (panel.NAME, panel.CONTROL),
            (panel.CONTROL, HOLD),
            (panel.SCHEDULED, BASE),
            (panel.NAME, panel.SCHEDULED),
            (demand.NAME, demand.MATCHED),
            (demand.MATCHED, HOLD),
            (HOLD, BASE),
        )
    elif version == study.VALUATION.version:
        tested = (valuation.NAME, impact.NAME)
        additional = {valuation.NAME: valuation.ARMS[1:], impact.NAME: (impact.CONTROL,)}
        diagnostics = (
            *((valuation.NAME, other) for other in additional[valuation.NAME]),
            (valuation.CONTROL, HOLD),
            (valuation.PRICE, valuation.CONTROL),
            (valuation.LATEST, valuation.CONTROL),
            (impact.NAME, impact.CONTROL),
            (impact.CONTROL, HOLD),
            (HOLD, BASE),
        )
    elif version == study.SEQUENCE.version:
        tested = (lowvol.NAME, opportunity.NAME)
        additional = {lowvol.NAME: lowvol.ARMS[1:], opportunity.NAME: (opportunity.CONTROL,)}
        diagnostics = (
            (lowvol.NAME, lowvol.CONTROL),
            (lowvol.NAME, lowvol.SHORT),
            (lowvol.CONTROL, HOLD),
            (lowvol.SHORT, lowvol.CONTROL),
            (opportunity.NAME, opportunity.CONTROL),
            (opportunity.CONTROL, HOLD),
            (HOLD, BASE),
        )
    elif version == study.FILINGS.version:
        pairs = study.filings.PAIRS
        tested = tuple(main for main, _ in pairs)
        additional = {main: (peer,) for main, peer in pairs}
        diagnostics = (*pairs, *((peer, HOLD) for _, peer in pairs), (HOLD, BASE))
    elif version == study.RELATIVE.version:
        tested = (beta.NAME, payout.NAME)
        additional = {beta.NAME: (beta.CONTROL,), payout.NAME: (payout.CONTROL,)}
        diagnostics = (
            beta.ARMS,
            payout.ARMS,
            (beta.CONTROL, HOLD),
            (payout.CONTROL, HOLD),
            (HOLD, BASE),
        )
    elif version == study.SIZING.version:
        return (
            {resize.NAME: (BASE, HOLD, resize.ADD, resize.CUT, resize.CONTROL)},
            (
                *product(resize.ARMS, (BASE, HOLD)),
                (resize.NAME, resize.ADD),
                (resize.NAME, resize.CUT),
                (resize.NAME, resize.CONTROL),
                (HOLD, BASE),
            ),
        )
    elif version == study.STRUCTURE.version:
        return (
            {
                structure.PULLBACK: (BASE, HOLD, *structure.ENTRY[1:]),
                structure.SELL: (BASE, HOLD, structure.STALL),
            },
            (
                *product(structure.ARMS, (BASE, HOLD)),
                *((structure.PULLBACK, other) for other in structure.ENTRY[1:]),
                structure.EXIT,
                (HOLD, BASE),
            ),
        )
    elif version == study.GROWTH.version:
        growth = study.filings.growth
        queue, profit = growth.ORDINARY_QUEUE, growth.PROFIT
        return (
            {growth.NAME: (BASE, HOLD, queue, profit)},
            (
                *product((queue, profit, growth.NAME), (BASE, HOLD)),
                (growth.NAME, queue),
                (growth.NAME, profit),
                (HOLD, BASE),
            ),
        )
    else:
        raise ValueError("unknown income comparison")
    required = {n: (BASE, HOLD, *additional.get(n, ())) for n in tested}
    pairs = (*product(tested, (BASE, HOLD)), *diagnostics)
    return required, pairs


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
        required, pairs = _comparisons(result["version"])
        contrasts = [
            _compare(result, grids, books, name, ref, interval)
            for interval in (60, 20)
            for name, ref in pairs
        ]
        primary = {
            (r["name"], r["reference"]): r["passed"] for r in contrasts if r["interval"] == 60
        }
        decisions = {
            n: all(primary[n, ref] for ref in references) for n, references in required.items()
        }
        return dict(
            contract=receipt["contract"],
            body_sha256=study.digest(receipt),
            levels=levels,
            contrasts=contrasts,
            decisions=decisions,
            **({"signals": receipt["signals"]} if "signals" in receipt else {}),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--replay", action="store_true", help="read the frozen DuckLake snapshot")
    source.add_argument("--read", nargs=2, metavar=("STAMP", "PACKED_SHA256"))
    variant = parser.add_mutually_exclusive_group()
    for design, help_text in (
        (study.INDUSTRY, "the separate industry study"),
        (study.VALUATION, "relative yield and impact exits"),
        (study.MULTIFACTOR, "grouped scores, demand and risk exits"),
        (study.SEQUENCE, "sequential yield and volatility screens, replacement decisions"),
        (study.FILINGS, "operating deterioration at original annual disclosures"),
        (study.RELATIVE, "relative entry strength and reinvestment of paid dividends"),
        (study.SIZING, "size each account one lot at a time without closing positions"),
        (study.STRUCTURE, "buy pullbacks and test volume stalls as separate sell signals"),
        (study.GROWTH, "compare same-year growth before selling and track the next purchase"),
    ):
        variant.add_argument(
            "--" + design.label.removeprefix("income-"),
            dest="design",
            action="store_const",
            const=design,
            help=help_text,
        )
    parser.set_defaults(design=study.BREADTH)
    parser.add_argument("--store", help="persist a verified replay under local yyyyMMdd-HHmm")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--detail", action="store_true", help="full paired evidence as JSON")
    output.add_argument("--tables", action="store_true", help="60-day study tables as Markdown")
    args = parser.parse_args()
    design = args.design
    if args.store is not None:
        if not args.replay:
            parser.error("--store requires --replay")
        study.receipt_path(args.store, design)
    receipt = study.run(design) if args.replay else study.read(*args.read, design)
    report = summarize(receipt)
    if not args.detail and not args.tables:
        report = {k: report[k] for k in ("contract", "body_sha256", "decisions")}
    if args.store:
        report["packed_sha256"] = study.store(args.store, receipt, design)
    elif args.read:
        report["packed_sha256"] = args.read[1]
    if args.tables:
        print(income_tables.render(report))
    else:
        print(json.dumps(study.encoded(report), ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
