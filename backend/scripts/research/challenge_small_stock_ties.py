"""Predefined paired permutations of equal-priority candidates. No seed selection."""

import argparse
import json
from functools import partial
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    challenge_small_stock_drawdown as risk,
    challenge_small_stock_market_budget as market,
    challenge_small_stock_turnover as turn,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)

SEEDS = ((0, 1), (2, 3))
ORDER = "day-symbol-permutation-v1"


def tie(seed, day, symbol):
    # Final symbol fallback makes the ordering independent of the process hash seed.
    key = f"{ORDER}|{seed}|{day.isoformat()}|{symbol}".encode("ascii")
    return sha256(key).digest(), symbol


class Permuted(turn.Buffered):
    def __init__(self, costs, policy, *, seed, reverse):
        super().__init__(costs, policy)
        if (
            type(seed) is not int or seed not in (*SEEDS[0], *SEEDS[1])
            or type(reverse) is not bool
        ):
            raise ValueError("unregistered tie break")
        self.seed = seed
        self.reverse = reverse

    def tie_key(self, d):
        return partial(tie, self.seed, d)


def arms(part):
    if type(part) is not int or part not in (0, 1):
        raise ValueError("unknown batch")
    return {
        f"s{seed}{direction}": partial(Permuted, seed=seed, reverse=direction == "r")
        for seed in SEEDS[part] for direction in ("f", "r")
    }


def run(decisions, study, reference, part):
    frozen = risk.read_archive(reference, market.ARCHIVE)
    books = arms(part)
    budgets = dict.fromkeys(carry.verify_status(), turn.HALF)
    report = carry.run(
        decisions, study, names=(carry.BASE, *books), extra=dict.fromkeys(books, budgets),
        variants={k: partial(turn.Turnover, kind=cls) for k, cls in books.items()},
    )
    market.verify_control(report, frozen)
    for x in report["phases"]:
        for accounts in x["accounts"].values():
            accounts.pop(carry.BASE)
            for row in accounts.values():
                if "total" in row:
                    row["same_trades_before_friction"] = (
                        row["total"] + row["costs"]["friction"]/small.CASH
                    )
                    # The ordering sensitivity needs no duplicate equity series.
                    del row["month_ends"]
    report.update(
        reference_sha256=market.ARCHIVE, order=ORDER, registered=SEEDS,
        part=part, budget=turn.HALF,
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--part", type=int, choices=(0, 1), required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(
            args.decisions.read_bytes(), args.study.read_bytes(), args.reference.read_bytes(),
            args.part,
        ), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
