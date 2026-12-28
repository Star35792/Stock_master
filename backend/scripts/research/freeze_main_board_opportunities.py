"""Seal a bounded research tape. No prices, account returns or forward returns are stored."""

import json

import duckdb

from scripts.research import (
    main_board_opportunities as candidate,
    replay_main_board_windows as windows,
)

paired, replay = windows.paired, windows.replay
VERSION = "main_board_compact_opportunities_v1"


def pack(groups):
    if set(groups) != set(candidate.ARMS):
        raise ValueError("unexpected arms")
    names, ranked, rows = {}, {}, []
    for arm in candidate.ARMS:
        ordered = []
        for v in groups[arm]:
            i = names.setdefault(v.symbol, len(names))
            trend = None if v.momentum is None else int(v.momentum > 0)
            item = (v.symbol, v.industry, trend, v.z)
            if i == len(rows):
                rows.append(item)
            elif rows[i] != item:
                raise ValueError("different observation for the same stock")
            ordered.append(i)
        limit = paired.ranks.BAND if arm == "old" else candidate.LIMIT
        if len(set(ordered)) != len(ordered) or len(ordered) > limit:
            raise ValueError("invalid rank list")
        ranked[arm] = ordered
    return rows, ranked


def segment(con, label, store, anchor, elapsed, ds, tape):
    ref, scope = paired.ref, paired.ranks.scope
    period = ref.PERIODS[label]
    replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
    universe = scope.catalog(con)
    control = replay.control_digest(con, period.history, period.end)
    calendar = ref.period_days(con, period)
    if (
        universe.sha256 != paired.ranks.CATALOG or control != anchor["control_sha256"]
        or calendar[ref.TRAIN:] != ds
        or elapsed and elapsed[-ref.TRAIN:] != calendar[:ref.TRAIN]
    ):
        raise ValueError("changed calendar or inputs")
    scope.verify_days(con, ds)
    ref.build_history(con, break_ambiguous_actions=True)
    panel, proof = candidate.opportunities(con, ds, universe, tape)
    if (
        list(panel) != ds or proof["eligible_sha256"] != anchor["eligible_sha256"]
        or proof["rated"] != anchor["rated"] or proof["removed"] != anchor["removed"]
        or control != replay.control_digest(con, period.history, period.end)
        or universe.sha256 != scope.catalog(con).sha256
    ):
        raise ValueError("unverified eligibility, market or calendar")
    return proof, [(d, *pack(panel[d])) for d in ds]


def run():
    anchor, _, source, days, store, files, tape = windows.attribution.current()
    entries, reports = [], {}
    for label in paired.study.PERIODS:
        start = len(entries)
        prior = source["periods"][label]
        end = start + len(prior["tape"])
        with duckdb.connect(config={
            "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label], records = segment(
                con, label, store, prior, days[:start], days[start:end], tape[start:end],
            )
        entries.extend(records)
    if (
        days != [d for d, _, _ in entries] or days != windows.carry.verify_status()
        or files != replay.verified_files(store, paired.ref.RELEASE)
    ):
        raise ValueError("status or market changed")
    return dict(
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, reports=reports,
        calendar_sha256=replay.digest(days), tape_sha256=replay.digest(entries), tape=entries,
        **{k: anchor[k] for k in (
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
        )},
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
