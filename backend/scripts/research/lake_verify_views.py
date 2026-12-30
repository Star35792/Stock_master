"""Independent live-key reconciliation, timed scans, and pinned replay/rollback proof."""

import json
from datetime import date
from time import monotonic

import duckdb

from scripts.research import (
    lake_inputs as src,
    lake_market,
    migrate_research_lake as lake,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)


def samples(c, prefix):
    probes = {
        "bars": f"SELECT symbol,trade_date,close,volume,amount FROM {prefix}market.daily_bar "
        "WHERE trade_date BETWEEN '2025-01-01' AND '2025-12-31' "
        "AND quality_status='trusted' AND is_suspect IS FALSE AND adjust_type='none'",
        "factor": f"SELECT symbol,trade_date,factor_name,factor_version,value "
        f"FROM {prefix}factor.factor_value "
        "WHERE trade_date BETWEEN '2026-12-14' AND '2026-12-18'",
        "status": f"SELECT symbol,trade_date,status,source_name FROM "
        f"{prefix}market.security_status_event "
        "WHERE trade_date BETWEEN '2025-01-01' AND '2025-12-31'",
    }
    out = {}
    for name, q in probes.items():
        times = []
        previous = None
        for _ in range(3):
            start = monotonic()
            row = c.execute("SELECT count(*),bit_xor(hash(t)) FROM (" + q + ") AS t").fetchone()
            times.append(round(monotonic() - start, 4))
            if not row[0] or (previous and previous != row):
                raise ValueError("empty or unstable benchmark")
            previous = row
        out[name] = dict(data=row, seconds=times)
    return out


def timed():
    with src.source() as c:
        c.execute(
            "CREATE VIEW market.security_status_event AS FROM ctrl.market.security_status_event"
        )
        before = samples(c, "")
        lake.attach(c, src.ROOT, snapshot=lake.verify_ready()["snapshot"])
        after = samples(c, "lake.")
    for name, probe in before.items():
        if probe["data"] != after[name]["data"]:
            raise ValueError(f"unmatched timing: {name}")
    return dict(source=before, lake=after)


def effective(snapshot):
    result = {}
    with src.WarmLayerStore().connect(read_only=True) as c:
        c.execute(
            "SET threads=2;SET memory_limit='3500MB';SET max_temp_directory_size='12GB';"
            " SET preserve_insertion_order=false;SET TimeZone='UTC'"
        )
        lake.attach(c, src.ROOT, snapshot=snapshot)
        for name in src.WARM:
            rows = 0
            start = monotonic()
            for _, where in lake.split(name):
                trust = src.TRUST.get(name, "true")
                c.execute(
                    f"CREATE OR REPLACE TEMP TABLE live_source AS FROM {name} "
                    f"WHERE ({where}) AND ({trust})"
                )
                table = name.split(".")[1]
                union = (
                    f"FROM lake.{name} WHERE ({where}) UNION ALL "
                    f"FROM lake.tail.{table} WHERE ({where})"
                )
                lake.identical(c, "FROM live_source", union)
                rows += c.execute("SELECT count(*) FROM live_source").fetchone()[0]
            result[name] = dict(rows=rows, seconds=round(monotonic() - start, 3))
            print("live", name, result[name], flush=True)
    return result


def smoke():
    start, end = date(2022, 1, 1), date(2024, 4, 23)
    with duckdb.connect(config={"threads": 2, "memory_limit": "3GB"}) as c:
        replay.prepare_market(c, src.WarmLayerStore(), src.TAG, start, end)
        inputs = replay.control_digest(c, start, end)
        days = carry.verify_status()
        status = carry.status_digest(c, days)
        if status != carry.STATUS:
            raise ValueError("historical status changed")
        route = (
            "lake"
            if c.execute(
                "SELECT count(*) FROM duckdb_databases() WHERE database_name='lake'"
            ).fetchone()[0]
            else "source"
        )
        return route, dict(control=inputs, status=status, days=len(days))


def verify():
    receipt = lake.verify_ready()
    timing = timed()
    print("timed", timing, flush=True)
    with lake_market.snapshot() as version:
        path, proof = smoke()
        if path != "lake":
            raise ValueError("wrong destination")
        print("smoke", proof, flush=True)
        live = effective(version)
    path, rollback = smoke()
    if path != "source" or proof != rollback:
        raise ValueError("source rollback mismatch")
    out = dict(
        timing=timing,
        live=live,
        rollback=proof,
        snapshot=receipt["snapshot"],
        source=receipt["source"],
        research_only=True,
    )
    target = src.ROOT / "reconcile.json"
    if target.exists():
        prior = json.loads(target.read_bytes())
        if prior["snapshot"] != version or prior["rollback"] != proof:
            raise ValueError("changed snapshot")
    else:
        lake.publish(target, out)
    print("rollback", path, proof, flush=True)


if __name__ == "__main__":
    verify()
