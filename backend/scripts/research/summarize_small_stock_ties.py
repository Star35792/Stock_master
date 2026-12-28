"""Compare all registered orderings on identical offsets, without choosing a winner."""

import json
from collections import Counter
from decimal import Decimal as D
from pathlib import Path
from statistics import median

from scripts.research import challenge_small_stock_ties as study

FILES = {
    "20261228-0625-small-continuous-bound.json":
        "316d9cb7dd8d247618a314a09cc656f18ed0a205832bbce65a223955ae7257c3",
    "20261228-0656-small-turnover.json":
        "8687e65814f7f19a2f759bd71280f4dfc6cd2892ac4c82222b92720c7c4746ef",
    "20261228-0720-small-permutations-0.json":
        "20fad9fb6eb24c7c0c73b3f66fbe578f364ab9c5fd5473fad525ec40c8ea769b",
    "20261228-0724-small-permutations-1.json":
        "d5867fbec27b2c0998fa898e9ed766cc7423ff01c01eb5741c7f284bb6ce4168",
}
BASE = study.carry.BASE
MODES = study.carry.MODES
GROUPS = ((BASE,), ("buffer", "reverse"), tuple(study.arms(0)), tuple(study.arms(1)))
NAMES = sum(GROUPS, ())


def verify(reports):
    if len(reports) != len(GROUPS):
        raise ValueError("missing report")
    origin = reports[0]
    keep = {k: v for k, v in origin.items() if k != "phases"}
    for j, report in enumerate(reports):
        if (
            any(report[k] != v for k, v in keep.items())
            or [p["offset"] for p in report["phases"]] != list(range(study.carry.HOLD))
            or j and (
                report["reference_sha256"] != study.market.ARCHIVE
                or D(report["budget"]) != study.turn.HALF
            )
            or j >= 2 and (
                report["part"] != j-2 or report["order"] != study.ORDER
                or report["registered"] != [list(s) for s in study.SEEDS]
            )
        ):
            raise ValueError("inconsistent batch, order or replay identity")
        for first, p in zip(origin["phases"], report["phases"], strict=True):
            if (
                any(first[k] != p[k] for k in ("offset", "decisions", "first"))
                or set(p["accounts"]) != set(MODES)
            ):
                raise ValueError("different review grids")
            for book in p["accounts"].values():
                if not set(GROUPS[j]) <= book.keys() or j >= 2 and set(GROUPS[j]) != book.keys():
                    raise ValueError("unexpected ordering variants")
                for name in GROUPS[j]:
                    row = book[name]
                    if ("total" in row) == ("blocked" in row) or (
                        "blocked" in row and not row["blocked"]
                    ):
                        raise ValueError("ambiguous account")
                    if "blocked" in row:
                        continue
                    costs = row["costs"]
                    fees = sum(D(costs[k]) for k in (
                        "commission", "exchange_fee", "stamp_duty", "transfer_fee",
                    ))
                    if (
                        D(row["total"]) != D(row["final"])/study.small.CASH-1
                        or row["decisions"] != p["decisions"]
                        or row["boundaries"][-1]["day"] != origin["months"][-1]
                        or D(row["boundaries"][-1]["equity"]) != D(row["final"])
                        or sum(x["trades"] for x in row["boundaries"]) != row["trades"]
                        or D(costs["commission"]) != study.small.MINIMUM*row["trades"]
                        or fees != D(costs["fees"])
                        or fees + D(costs["slippage_cost"]) != D(costs["friction"])
                        or j >= 2 and D(row["same_trades_before_friction"]) != gross(row)
                    ):
                        raise ValueError("inconsistent account reconciliation")


def gross(account):
    # Only reverse the posted transaction costs on the identical trades.
    return D(account["total"]) + D(account["costs"]["friction"])/study.small.CASH


def paired(rows, name):
    if not rows:
        return None
    pairs = [(p[BASE], p[name]) for p in rows]
    changes = [
        (D(v["total"])-D(b["total"]), D(v["drawdown"])-D(b["drawdown"])) for b, v in pairs
    ]
    return dict(
        count=len(pairs),
        net=median(a for a, _ in changes),
        smaller_loss=median(b for _, b in changes),
        higher=sum(a > 0 for a, _ in changes),
        shallower=sum(b > 0 for _, b in changes),
        both=sum(a > 0 and b > 0 for a, b in changes),
        trades=median(D(v["trades"]) for _, v in pairs),
        turnover=median(D(v["turnover"]) for _, v in pairs),
        costs=median(D(v["costs"]["friction"]) for _, v in pairs),
        gross_delta=median(gross(v)-gross(b) for b, v in pairs),
        exposure=median(D(v["exposure"]) for _, v in pairs),
    )


def aggregate(reports):
    verify(reports)
    pages = {
        mode: [
            {name: report["phases"][i]["accounts"][mode][name]
             for report, group in zip(reports, GROUPS, strict=True) for name in group}
            for i in range(study.carry.HOLD)
        ] for mode in MODES
    }
    output = {}
    for mode, rows in pages.items():
        required = ("base", "stress") if mode in ("base", "stress") else (mode,)
        offsets = [
            i for i in range(len(rows))
            if all("total" in pages[m][i][n] for m in required for n in NAMES)
        ]
        common = [rows[i] for i in offsets]
        output[mode] = dict(
            offsets=offsets,
            common={n: paired(common, n) for n in NAMES},
            paired={n: paired([p for p in rows if all(
                "total" in p[k] for k in (n, BASE)
            )], n) for n in NAMES},
            blocked={
                n: Counter(p[n]["blocked"] for p in rows if "blocked" in p[n]) for n in NAMES
            },
        )
    return dict(
        research_only=True, sources=FILES, scenarios=output,
        pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
    )


def run(root=Path("data/backtests")):
    return aggregate([
        study.risk.read_archive((root/name).read_bytes(), expected)
        for name, expected in FILES.items()
    ])


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False))
