"""Optional bounded raw-only evidence collection for the frozen recent main-board study."""

import argparse
import hashlib
import json
from datetime import date, datetime
from importlib import import_module
from itertools import batched
from pathlib import Path

from scripts.ingest import collect_stock_fill_gaps as writer
from scripts.research import (
    audit_main_board_fills as audit,
    challenge_small_stock_drawdown as risk,
    replay_dynamic_stock_pool as replay,
)

FILE = "20261228-0932-main-board-evidence.json"
CHECKSUM = "ec38e82aba58f0a26dfab61b06d6b540ce1782bd1d719d1098a5648ff2f39ef7"
KEYS = "ed1271460209d62f622d4194b8287f6782d4e15d68cb9f92fddd41418f7c35ee"
GAPS = "0f6bbc136b8438a11b52e702b9f1d661a18ff9110235c55d80af912daee356b2"


def focus(report):
    row = report["coverage"]["recent"]["trend"]
    if (
        not report["ex_post"] or not report["research_only"] or report["pit_verified"]
        or report["tradability_verified"] or report["survivorship_bias_resolved"]
        or report["replay_sha256"] != audit.ANCHOR or report["version"] != audit.VERSION
        or (row["completed"], row["fills"], row["inferred"], row["unique"]) != (60, 853, 578, 575)
        or row["keys_sha256"] != KEYS
    ):
        raise ValueError("different recent exposure")
    missing = [(s, date.fromisoformat(d)) for s, d in row["gaps"]]
    if (
        missing != sorted(set(missing)) or len(missing) != row["missing"]
        or replay.digest(missing) != row["gaps_sha256"]
        or sum(row["counts"].values()) + len(missing) != row["unique"]
        or sum(row["weighted"].values()) != row["inferred"]
    ):
        raise ValueError("inconsistent receipt accounting")
    return missing


def groups(previous, current):
    frozen, pending = focus(previous), focus(current)
    if (
        len(frozen) != 518 or replay.digest(frozen) != GAPS
        or any(previous[k] != current[k] for k in (
            "market_sha256", "quotes_sha256", "release", "status_sha256",
        ))
        or datetime.fromisoformat(previous["as_of"]) > datetime.fromisoformat(current["as_of"])
        or not set(pending) <= set(frozen)
    ):
        raise ValueError("changed frozen main-board evidence scope")
    return [
        group for day in sorted({d for _, d in pending})
        for group in batched(
            (writer.vendor.Request(s, d, d, "d") for s, d in pending if d == day),
            8, strict=False,
        )
    ]


def encoded(row):
    return json.dumps(row, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def observe(*, cutoff=None):
    return json.loads(encoded(audit.run(cutoff)))


def verify_history(previous):
    historical = observe(cutoff=datetime.fromisoformat(previous["as_of"]))
    if hashlib.sha256(encoded(historical).encode()).hexdigest() != CHECKSUM:
        raise ValueError("changed original receipt history")


def run(*, collect=False):
    previous = risk.read_archive((Path("data/backtests") / FILE).read_bytes(), CHECKSUM)
    audit.path()
    current = observe()
    todo = groups(previous, current)
    print(encoded(dict(batches=len(todo), requests=sum(map(len, todo)))), flush=True)
    if collect and todo:
        verify_history(previous)
        try:
            writer._append_groups(todo, import_module("baostock"))
            current = observe()
            if groups(previous, current):
                raise RuntimeError("incomplete post-collection review")
        finally:
            verify_history(previous)
    return current


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    print(encoded(run(collect=args.collect)))
