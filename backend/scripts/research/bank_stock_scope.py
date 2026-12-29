"""Freeze the banking audit from the verified B menu, before evaluating financials."""

import json
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path

from scripts.research import annual_stock_scope as annual

PLAN = "20261228-1842-bank-stock-quality"
FILE = Path("data/backtests") / f"{PLAN}-scope.json"
# These are data-procurement labels only. Confirm the bank on the dated issuer report.
LABELS = frozenset(("银行Ⅱ", "申万-4801"))
KEYS = "617ed642c0edcf8e385fe0bbb12cb556ef0518c9bb35ab41aeb1177b4f49332a"
MENU = "aa3522fe165364e20a493076c2dede6b7db5954d83d54ee59ba626d3af65ca87"


def witness(menus, panel):
    if (
        len(menus) != 1440 or list(menus) != sorted(set(menus))
        or min(menus) != annual.START or max(menus) != annual.END
        or panel["shortlists"]["income"] != MENU
    ):
        raise ValueError("unexpected bank research menu")
    first, labels = {}, Counter()
    count = 0
    for day, menu in menus.items():
        if day != menu.day:
            raise ValueError("bank research calendar changed")
        for pick in menu.close["income"]:
            count += 1
            if pick.industry in LABELS:
                labels[pick.industry] += 1
                first.setdefault(pick.symbol, str(day))
    return dict(
        plan=PLAN, first=first, labels=dict(labels), eligible=count, research_only=True,
        income=MENU,
    )


def targets(proof):
    if (
        proof["plan"] != PLAN or proof["research_only"] is not True or proof["income"] != MENU
        or proof["labels"] != {"银行Ⅱ": 6333, "申万-4801": 532} or proof["eligible"] != 12598
        or len(proof["first"]) != 21
    ):
        raise ValueError("bank review population changed")
    keys = []
    for symbol, first in sorted(proof["first"].items()):
        day = date.fromisoformat(first)
        if not annual.START <= day <= annual.END:
            raise ValueError("unexpected bank eligibility date")
        keys.extend((symbol, y) for y in range(day.year - (2 if day.month <= 4 else 1), 2026))
    if len(keys) != 124 or sha256(_json(keys)).hexdigest() != KEYS:
        raise ValueError("unexpected bank scope")
    return tuple(keys)


def _json(data):
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()


def freeze(menus, panel):
    proof = witness(menus, panel)
    keys = targets(proof)
    blob = _json(proof)
    if len(blob) > 5_000:
        raise ValueError("oversized bank request")
    if not FILE.exists():
        with FILE.open("xb") as handle:
            handle.write(blob)
    if blob != FILE.read_bytes():
        raise ValueError("bank request has changed")
    return len(proof["first"]), len(keys), sha256(blob).hexdigest()


def read(expected):
    blob = FILE.read_bytes()
    if len(blob) > 5_000 or sha256(blob).hexdigest() != expected:
        raise ValueError("unknown bank request manifest")
    proof = json.loads(blob)
    if _json(proof) != blob:
        raise ValueError("noncanonical bank request")
    return targets(proof)
