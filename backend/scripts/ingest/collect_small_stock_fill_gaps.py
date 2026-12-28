"""Bounded raw-only follow-up to the frozen regular-offset small-account evidence."""

import argparse
import json
from datetime import date, datetime
from importlib import import_module
from itertools import batched
from pathlib import Path

from scripts.ingest import collect_stock_fill_gaps as original
from scripts.research import (
    audit_small_stock_fill_evidence as audit,
    challenge_small_stock_drawdown as risk,
    replay_dynamic_stock_pool as replay,
)

FROZEN = "e8d257e0f4aa33abe8817b272bded447905f965ab016486e55eb3400a7e7e6ff"
REGULAR = "703e8a0a1bfa489b2d537df36960075b4a4820363de816003446194cd42211e6"
GAPS = "afd48ba4e6a9282f15ac600888a5555ba422b63123a1508581b497dac6b32dfc"


def groups(previous, current):
    first = [(s, date.fromisoformat(d)) for s, d in previous["regular_missing"]]
    missing = current["regular_missing"]
    if (
        len(first) != 31 or first != sorted(set(first)) or replay.digest(first) != GAPS
        or previous["regular_sha256"] != REGULAR
        or any(current[key] != previous[key] for key in (
            "market_sha256", "schedule_sha256", "decisions_sha256", "control_sha256",
            "regular_sha256", "all_keys_sha256", "status_sha256", "release", "regular_unique",
        ))
        or datetime.fromisoformat(current["as_of"]) < datetime.fromisoformat(previous["as_of"])
        or missing != sorted(set(missing)) or not set(missing).issubset(first)
    ):
        raise ValueError("changed regular small-account evidence scope")
    return [
        batch for day in sorted({d for _, d in missing})
        for batch in batched(
            (original.vendor.Request(s, d, d, "d") for s, d in missing if d == day),
            8, strict=False,
        )
    ]


def run(signals, schedule, frozen_bytes, *, collect=False):
    previous = risk.read_archive(frozen_bytes, FROZEN)
    current = audit.run(signals, schedule)
    pending = groups(previous, current)
    print(json.dumps(dict(batches=len(pending), missing=sum(map(len, pending)))), flush=True)
    if collect and pending:
        original._append_groups(pending, import_module("baostock"))
        current = audit.run(signals, schedule)
        if groups(previous, current):
            raise RuntimeError("incomplete small-account post-collection check")
    return current


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    result = run(
        args.decisions.read_bytes(), args.study.read_bytes(), args.frozen.read_bytes(),
        collect=args.collect,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
