"""Ex-post benchmarks only. No strategy callback or price feed to a decision module."""

import argparse
import json
from decimal import Decimal as D
from pathlib import Path
from statistics import median

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.repositories.market import index_history
from app.services import csi300_history as index
from scripts.research import (
    challenge_small_stock_drawdown as risk,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)

ARCHIVE = "8fe39bd38f223b9f6ceff6d9581619935cf8912032cb02858f00912355751470"


def passive(sequence, share=D(1)):
    """At the first close set aside the cash share. No later rebalance or interest."""
    if (
        not 0 <= share <= 1 or len(sequence) < 2
        or any(not isinstance(x, D) or not x.is_finite() or x <= 0 for x in sequence)
    ):
        raise ValueError("incomplete or invalid benchmark")
    peak = sequence[0]
    loss = D()
    for level in sequence:
        peak = max(peak, level)
        cash = (1-share)*sequence[0]
        loss = min(loss, (cash+level*share)/(cash+peak*share)-1)
    return dict(total=share*(sequence[-1]/sequence[0]-1), drawdown=loss)


def comparisons(accounts, controls):
    usable = [row for row in accounts if "blocked" not in row]
    if not usable:
        return dict(comparable=0, excluded=len(accounts))
    gains, losses = [[D(row[k]) for row in usable] for k in ("total", "drawdown")]
    if any(not x.is_finite() or x <= -1 for x in gains+losses) or max(losses) > 0:
        raise ValueError("inconsistent account outcomes")
    diffs = {}
    for code, level in controls.items():
        diffs[code] = dict(
            median_delta=median(gains)-level["total"],
            median_drawdown_delta=median(losses)-level["drawdown"],
            higher=sum(g > level["total"] for g in gains),
            both=sum(
                g > level["total"] and d > level["drawdown"]
                for g, d in zip(gains, losses, strict=True)
            ),
        )
    return dict(
        comparable=len(gains), excluded=len(accounts)-len(gains), comparisons=diffs,
        median_total=median(gains), median_drawdown=median(losses),
    )


def segment(prices, totals, grid, original, phases):
    if (
        len(grid) != original["sessions"] or grid != sorted(set(grid))
        or (str(grid[0]), str(grid[-1])) != (original["start"], original["end"])
        or [row["offset"] for row in phases] != list(range(21))
        or any(row["first"] != str(grid[row["offset"]]) for row in phases)
        or not set(grid) <= prices.keys() & totals.keys()
    ):
        raise ValueError("mismatched closing calendar")
    price, total = [[series[d] for d in grid] for series in (prices, totals)]
    controls = dict(
        price=passive(price), gross=passive(total),
        half_gross=passive(total, D("0.50")), cash=passive(total, D()),
    )
    # Do not double count the separate 20-day postponement as another phase.
    groups = {
        key: comparisons([r["accounts"][key]["base"] for r in phases[:20]], controls)
        for key in phases[0]["accounts"]
    }
    return dict(
        start=grid[0], end=grid[-1], sessions=len(grid), days_sha256=replay.digest(grid),
        controls=controls, groups=groups,
    )


def run(phase_bytes, study_bytes):
    archived = risk.read_archive(phase_bytes, risk.CALENDAR)
    locked = risk.read_archive(study_bytes, ARCHIVE)
    if (
        locked["phase_sha256"] != risk.CALENDAR
        or locked["market_sha256"] != archived["market_sha256"]
        or D(locked["initial_cash"]) != 50000 or not locked["research_only"]
    ):
        raise ValueError("unbound strategy file")
    path = Path(settings.metadata_db_path).resolve(strict=True)
    engine = create_engine(
        f"duckdb:///{path.as_posix()}", connect_args={"read_only": True}, hide_parameters=True,
    )
    results, seen = {}, []
    try:
        with Session(engine) as db:
            prices, totals = index.verified_history(db)
            for label in study.PERIODS:
                time = ref.PERIODS[label]
                days = index_history.open_dates(db, "SH", time.history, time.end)
                grid = days[-time.sessions:]
                original = locked["periods"][label]
                model = archived["periods"][label]
                if (
                    model["sessions_sha256"] != replay.digest(days[-time.sessions-ref.TRAIN:])
                    or len(grid) != time.sessions or (grid[0], grid[-1]) != (time.start, time.end)
                    or original["control_sha256"] != model["control_sha256"]
                ):
                    raise ValueError("changed training calendar or control")
                results[label] = segment(prices, totals, grid, original, original["phases"])
                seen.extend(grid)
            if seen != list(prices) or seen != list(totals):
                raise ValueError("incomplete joint history")
    finally:
        engine.dispose()
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, ex_post=True, strategy_sha256=ARCHIVE,
        calendar_sha256=risk.CALENDAR, index_sha256=index.LEVEL_HASH,
        daily_provenance_sha256=index.HISTORY_HASH, price_sha256=index.PRICE_HASH,
        sessions=len(seen), full_passive=passive(list(totals.values())), periods=results,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(args.phases.read_bytes(), args.study.read_bytes()), default=str,
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
