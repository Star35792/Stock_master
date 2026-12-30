"""Reconcile the two archived controls against a fresh, read-only replay.

Run from backend/. No store flag, new backtest run, or replacement archive.
"""

import argparse
import json
from contextlib import nullcontext
from decimal import Context, localcontext

from scripts.research import (
    lake_inputs as src,
    lake_market,
    lake_replay_audit as audit,
    migrate_research_lake as migration,
)

SOURCE = (
    "20261229-0703-lake-source.json.gz",
    "3ca273f55eabfd2be0f4624b682abbb75dc10b0f7ab1ab06c73fb2320d4161b4",
    "bdcd4ff4a010baf626cc7604172fed14160741f7e5dfe385c813343f91196af6",
)
LAKE = (
    "20261229-0811-lake-control.json.gz",
    "abe254f154d7092ff6d5a526dfe9fe400cf3047f20a5709bf4c5364e75b50530",
    "09222f6ce8104c9efb8d7931afb9a7d9ae94d1d58e19297ea715396d5216aa7e",
)


def inventory():
    with src.source() as c:
        state = src.inventory(c)
    key = src.checkpoint_hash(state)
    receipt = migration.verify_ready()
    allowed = {migration.SHARED_V4C_INVENTORY, migration.SHARED_V5A_INVENTORY,
               migration.SHARED_V5FILES_INVENTORY}
    if key not in allowed or not migration.matches_ready_source(state, receipt):
        raise ValueError("expected the reconciled control and published dependencies")
    return key


def reconcile(source, lake, replay):
    if (lake["source_sha256"] != SOURCE[1] or lake["snapshot"] != 131
            or not all(x["research_only"] and x["automatic_promotion"] is False
                       for x in (source, lake, replay))):
        raise ValueError("unrecognized historical control")
    # Includes all account fields, blocked reasons, trading calendars and query batches.
    closes = audit.check(source, lake)
    audit.check(source, replay)
    audit.check(lake, replay)
    result = replay["result"]
    periods = [result["continuous"], *result["windows"]]
    counts, blocked = [], []
    for period, paths in zip(periods, replay["paths"], strict=True):
        accounts = period["accounts"]
        if len(accounts) != len(paths):
            raise ValueError("missing account path")
        counts.append(len(accounts))
        blocked.append(sum(bool(row.get("blocked")) for row in accounts))
    if counts != [480] * 7 or closes != 1_288_131:
        raise ValueError("incomplete historical replay")
    return dict(
        accounts=sum(counts), blocked=blocked, closes=closes, proof=replay["proof"],
        calendars=[p["calendar_sha256"] for p in periods],
        paths_sha256=src.checkpoint_hash(replay["paths"]),
        result_sha256=src.checkpoint_hash(result), batches=len(result["batches"]),
    )


def verify(*, lake=False):
    if lake_market._active.get() is not None:
        raise ValueError("unexpected active snapshot")
    start = inventory()
    source, locked = (audit.base.archives._open(*archive) for archive in (SOURCE, LAKE))
    audit.check(source, locked)
    route = lake_market.snapshot() if lake else nullcontext()
    with localcontext(Context(prec=28)), route as snap:
        if snap != (131 if lake else None):
            raise ValueError("unexpected replay route")
        replay = audit.run()
        proof = reconcile(source, locked, replay)
    if inventory() != start or lake_market._active.get() is not None:
        raise ValueError("history changed during reconciliation")
    return dict(inventory=start, snapshot=snap, seconds=replay["seconds"], **proof)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lake", action="store_true", help="replay using fixed snapshot 131")
    print(json.dumps(verify(**vars(parser.parse_args())), indent=2))
