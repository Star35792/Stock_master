"""Reconcile locked small-account fills ex post. Raw receipts cannot influence a signal."""

import argparse
import json
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import duckdb

from app.config.settings import settings
from scripts.ingest.baostock_daily_status import DAILY_DATASET
from scripts.research import (
    audit_stock_fill_evidence as proof,
    challenge_small_stock_drawdown as risk,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

NAMES = ("original20", "fixed30", "fixed50", "fixed100", "adaptive")


def after_fills(keys, adjacent, inputs, result, expected, st_sales):
    affected = []
    for trade in result.trades:
        key = trade.symbol, trade.trade_date
        if key not in adjacent.adjacent_keys:
            continue
        warned = adjacent.status[key] in {"st", "star_st"}
        if (
            key in affected or trade.symbol in inputs.events.get(trade.trade_date, {})
            or adjacent.bands[key][0] != "inferred_pre_close"
            or inputs.audit.bands[key][0] != "missing_reference"
            or (adjacent.status[key] != "normal" and not (warned and trade.side == "sell"))
        ):
            raise ValueError("unexpected inferred execution")
        if warned:
            st_sales.add(key)
        affected.append(key)
    if (
        expected["trades_sha256"] != replay.digest(result.trades)
        or len(affected) != expected["origins"].get("adjacent_close", 0)
        or len(result.trades) != expected["trades"]
    ):
        raise ValueError("small-account fills changed")
    keys.update(affected)
    return affected


def accounts(con, days, plans, anchors):
    previous = dict(zip(days[1:], days, strict=False))
    quotes, phases = {}, []
    warned = set()
    for offset in range(carry.HOLD):
        grid = days[offset::carry.HOLD]
        check = anchors[offset]["accounts"]
        records = {}
        for original in (True, False):
            key = "original20" if original else "retain8"
            universe = carry.needed(plans[key], grid, [])
            inputs, adjacent = small.inputs_for(con, universe, days)
            union = set()
            for name in NAMES:
                if (name == "original20") != original:
                    continue
                source = carry.PARENT.get(name, name)
                weights = {d: plans[source][d] for d in grid}
                row, result = locked.run(
                    con, days, (inputs, adjacent), weights, "base", guard=name in carry.PARENT,
                )
                expected = check[name]["base"]
                if (
                    not result
                    or json.loads(json.dumps(risk.reduced(row), default=str)) != expected
                ):
                    raise ValueError("recent orders or account outcomes changed")
                records[name] = after_fills(union, adjacent, inputs, result, expected, warned)
            for s, day in union:
                for d in (day, previous[day]):
                    k = s, d
                    bar = inputs.quotes[k]
                    if k in quotes and quotes[k] != bar:
                        raise ValueError("conflicting market bars")
                    quotes[k] = bar
        phases.append(records)
    return phases, SimpleNamespace(quotes=quotes, st_sales=warned)


def replay_first(signals, schedule):
    frozen = risk.read_archive(signals, carry.DECISIONS)
    source = risk.read_archive(schedule, carry.SCHEDULE)
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    for document in (frozen, source):
        if document["release"] != ref.RELEASE or document["market_sha256"] != replay.digest(files):
            raise ValueError("wrong market release")
    actual, prior = [doc["periods"]["recent"] for doc in (frozen, source)]
    period = ref.PERIODS["recent"]
    status_days = carry.verify_status()
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
    }) as con:
        replay.prepare_market(con, store, ref.RELEASE, period.history, period.end)
        control = replay.control_digest(con, period.history, period.end)
        days = ref.period_days(con, period)[ref.TRAIN:]
        if (
            control != actual["control_sha256"] or control != prior["control_sha256"]
            or days != status_days[-period.sessions:]
        ):
            raise ValueError("execution inputs changed")
        plans = carry.restore(days, actual["decisions"], prior["phases"])
        ref.build_history(con, break_ambiguous_actions=True)
        phases, inputs = accounts(con, days, plans, prior["phases"])
        if control != replay.control_digest(con, period.history, period.end):
            raise ValueError("control drift")
    if replay.verified_files(store, ref.RELEASE) != files or status_days != carry.verify_status():
        raise ValueError("market drift")
    return days, phases, inputs, control, source["market_sha256"], prior["phases"]


def by_day(keys):
    days = defaultdict(set)
    for key in keys:
        days[key[1]].add(key)
    return dict(days)


def merge_evidence(rows, exact):
    common = rows.keys() & exact.keys()
    for key in common:
        x, y = rows[key], exact[key]
        if (
            any(x[k] != y[k] for k in ("date", "code", "adjustflag", "tradestatus", "isST"))
            or any(Decimal(x[k]) != Decimal(y[k]) for k in (
                *proof.PRICE, "preclose", "volume", "amount",
            ))
        ):
            raise ValueError("conflicting targeted and full-day evidence")
    return exact | rows, sorted(common)


def evidence(path, requested, cutoff):
    if cutoff.utcoffset() is None or not requested:
        raise ValueError("aware cutoff and nonempty requests required")
    with duckdb.connect(path.as_posix(), read_only=True) as db:
        eligible = db.execute("""
            SELECT DISTINCT v.snapshot_date FROM raw.vendor_snapshot v
            JOIN raw.import_batch b ON b.id=v.batch_id
            WHERE v.source_name=? AND v.dataset=? AND b.status='success'
              AND b.source_name=v.source_name AND b.dataset=v.dataset
              AND b.finished_at<? AND v.snapshot_date IN (SELECT unnest(?))
        """, [proof.SOURCE, DAILY_DATASET, cutoff, list(requested)]).fetchall()
    rows, daily = proof.daily_rows(path, {d: requested[d] for d, in eligible}, cutoff)
    all_keys = set.union(*requested.values())
    with duckdb.connect(path.as_posix(), read_only=True) as db:
        available = db.execute("""
            SELECT DISTINCT json_extract_string(b.request_params, '$.symbol'), v.snapshot_date
            FROM raw.vendor_snapshot v JOIN raw.import_batch b ON b.id=v.batch_id
            WHERE v.source_name=? AND v.dataset=? AND b.status='success'
              AND b.source_name=v.source_name AND b.dataset=v.dataset
              AND b.finished_at<? AND v.snapshot_date IN (SELECT unnest(?))
              AND json_extract_string(b.request_params,'$.frequency')='d'
        """, [proof.SOURCE, proof.DATASET, cutoff, list(requested)]).fetchall()
        exact, targeted = proof.targeted_rows(db, sorted(all_keys & set(available)), cutoff)
    combined, overlap = merge_evidence(rows, exact)
    return combined, daily, targeted, overlap


def audit(days, phases, inputs, receipts, anchors):
    all_keys = {key for p in phases for values in p.values() for key in values}
    combined, absent = proof.compare(
        by_day(all_keys), days, inputs, receipts, st_sales=inputs.st_sales,
    )
    records = []
    for i, paths in enumerate(phases):
        rows = {}
        for name, keys in paths.items():
            if len(keys) != len(set(keys)):
                raise ValueError("duplicate key within account")
            part, gaps = proof.compare(
                by_day(keys), days, inputs, receipts, st_sales=inputs.st_sales,
            )
            if sum(part["counts"].values()) + len(gaps) != len(keys):
                raise ValueError("lost execution evidence")
            part.pop("turnover_differences")
            rows[name] = dict(
                trades=anchors[i]["accounts"][name]["base"]["trades"],
                inferred=len(keys), st_sales=len(inputs.st_sales.intersection(keys)),
                keys_sha256=replay.digest(keys), **part,
            )
        records.append(dict(offset=i, accounts=rows))
    regular = {key for keys in phases[0].values() for key in keys}
    return dict(
        unique=len(all_keys), combined=combined, phases=records,
        warned_sales=sorted(inputs.st_sales),
        regular_missing=sorted(regular.intersection(absent)),
        regular_unique=len(regular), regular_sha256=replay.digest(sorted(regular)),
        all_keys_sha256=replay.digest(sorted(all_keys)),
    )


def run(signals, schedule, as_of=None):
    days, phases, inputs, control, market, anchors = replay_first(signals, schedule)
    requested = by_day(key for p in phases for values in p.values() for key in values)
    cutoff = as_of or datetime.now(UTC)
    path = Path(settings.metadata_db_path).resolve(strict=True)
    receipts, daily, targeted, overlap = evidence(path, requested, cutoff)
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, ex_post=True, release=ref.RELEASE,
        market_sha256=market, control_sha256=control, schedule_sha256=carry.SCHEDULE,
        decisions_sha256=carry.DECISIONS, as_of=cutoff.astimezone(UTC).isoformat(),
        daily=daily, targeted=targeted, overlap=overlap, status_sha256=carry.STATUS,
        **audit(days, phases, inputs, receipts, anchors),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(
        run(args.decisions.read_bytes(), args.study.read_bytes(), args.as_of),
        default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
