"""Freeze the first ordinary-company appearance in the two prespecified stock lists."""

import json
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.market.stock_board import StockBoard, stock_board
from scripts.research import audit_pure_stock_financials as scope

PLAN = "20261228-1723-pure-stock-disclosures"
FILE = Path("data/backtests") / f"{PLAN}-scope.json"
START, END = date(2021, 1, 18), date(2026, 12, 25)


def witness(menus, panel):
    if (
        len(menus) != 1440 or list(menus) != sorted(set(menus))
        or min(menus) != START or max(menus) != END
    ):
        raise ValueError("wrong yearbook study period")
    first = {}
    for d, menu in menus.items():
        if d != menu.day:
            raise ValueError("misdated stock menu")
        for arm in ("income", "value"):
            for pick in menu.close[arm]:
                if pick.industry in scope.ORDINARY:
                    first.setdefault(pick.symbol, {}).setdefault(arm, str(d))
    return dict(
        plan=PLAN, research_only=True, first=first,
        shortlists={a: panel["shortlists"][a] for a in ("income", "value")},
    )


def targets(proof):
    out = set()
    if proof["plan"] != PLAN or proof["research_only"] is not True:
        raise ValueError("wrong report procurement plan")
    for symbol, entries in proof["first"].items():
        if (
            stock_board(symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
            or not entries or not entries.keys() <= {"income", "value"}
            or any(not START <= date.fromisoformat(v) <= END for v in entries.values())
        ):
            raise ValueError("invalid filing request")
        d = date.fromisoformat(min(entries.values()))
        out.update((symbol, y) for y in range(d.year - (2 if d.month <= 4 else 1), 2026))
    if not 0 < len(out) <= 6000:
        raise ValueError("unreviewed annual report count")
    return tuple(sorted(out))


def encode(proof):
    targets(proof)
    return json.dumps(proof, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def freeze(menus, panel):
    proof = witness(menus, panel)
    blob = encode(proof)
    if len(blob) > 300_000:
        raise ValueError("oversized filing scope")
    if not FILE.exists():
        with FILE.open("xb") as handle:
            handle.write(blob)
    if FILE.read_bytes() != blob:
        raise ValueError("annual report scope changed")
    return len(proof["first"]), len(targets(proof)), sha256(blob).hexdigest()


def read(expected):
    blob = FILE.read_bytes()
    if len(blob) > 300_000 or sha256(blob).hexdigest() != expected:
        raise ValueError("changed filing request evidence")
    proof = json.loads(blob)
    if encode(proof) != blob:
        raise ValueError("noncanonical filing scope")
    return targets(proof)
