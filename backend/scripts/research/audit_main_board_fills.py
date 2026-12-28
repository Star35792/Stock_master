"""After the main-board replay, reconcile inferred opening fills with independent receipts."""

import argparse
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import duckdb

from app.config.settings import settings
from scripts.research import (
    audit_small_stock_fill_evidence as audit,
    challenge_small_stock_drawdown as risk,
    compare_stock_risk_filters as ref,
    main_board_eligibility as scope,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)

ARCHIVE = "20261228-0927-main-board-matched.json"
ANCHOR = "0925e263cf971bb3d846c302c60f8b053f00cd9dc790809c4266af6c99bc26cc"
VERSION = "main-stock-independent-receipts-v1"


def requested(block, earlier, days):
    if (
        replay.digest(block["adjacent"]) != block["adjacent_sha256"]
        or replay.digest(days) != block["calendar_sha256"]
        or set(block["adjacent"]) != set(paired.ARMS)
    ):
        raise ValueError("different evidence scope or sessions")
    accounts = paired.index(block, earlier=paired.index(earlier))
    valid = set(days[1:])
    groups = {}
    for name in paired.ARMS:
        paths = [accounts[60, i, name, "base"] for i in range(60)]
        complete = [x for x in paths if "total" in x]
        records = block["adjacent"][name]
        keys = [(s, date.fromisoformat(d)) for s, d, _ in records]
        if (
            not keys or keys != sorted(set(keys))
            or any(not scope.ordinary(s) or d not in valid or scope.pre_merger(s, d)
                   for s, d in keys)
            or any(type(n) is not int or not 1 <= n <= len(complete) for _, _, n in records)
            or sum(n for _, _, n in records)
            != sum(x["audit"].get("adjacent_fills", 0) for x in complete)
        ):
            raise ValueError("invalid inferred fill counts")
        groups[name] = (
            {key: row[2] for key, row in zip(keys, records, strict=True)},
            len(complete), sum(x["trades"] for x in complete),
        )
    return groups


def quote_pairs(store, days, keys):
    prev = dict(zip(days[1:], days, strict=False))
    wanted = sorted(keys | {(s, prev[d]) for s, d in keys})
    symbols, dates = zip(*wanted, strict=True)
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
    }) as con:
        con.execute("CREATE SCHEMA market")
        con.execute(replay.warm_daily_bar_view(store, ref.RELEASE))
        cur = con.execute("""
            SELECT b.symbol,b.trade_date,open,high,low,close,pre_close,volume,amount,
                   source_name,selected_raw_id,quality_status,is_suspect,adjust_type,
                   is_suspended,limit_up,limit_down
            FROM market.daily_bar b
            JOIN (SELECT unnest(?) symbol, unnest(?) trade_date) w USING(symbol,trade_date)
            WHERE security_type='stock' AND adjust_type='none'
            ORDER BY b.symbol,b.trade_date
        """, [list(symbols), list(dates)])
        columns = [col[0] for col in cur.description]
        rows = cur.fetchall()
    if [x[:2] for x in rows] != wanted:
        raise ValueError("missing or duplicate adjacent market bars")
    quotes = {r[:2]: SimpleNamespace(**dict(zip(columns, r, strict=True))) for r in rows}
    for key, bar in quotes.items():
        if (
            not bar.source_name or bar.source_name == audit.proof.SOURCE
            or bar.quality_status != "trusted" or bar.is_suspect or bar.is_suspended is not False
            or not (0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high)
            or bar.amount <= 0 or bar.volume <= 0
            or (key in keys and any(x is not None for x in (
                bar.pre_close, bar.limit_up, bar.limit_down,
            )))
        ):
            raise ValueError("untrusted or non-independent opening pair")
    return SimpleNamespace(quotes=quotes), replay.digest(rows)


def reconcile(days, inputs, receipts, records, *, gaps):
    weights, completed, trades = records
    matched = Counter()
    previous = dict(zip(days[1:], days, strict=False))
    comparison, missing = audit.proof.compare(audit.by_day(weights), days, inputs, receipts)
    for key, repeat in weights.items():
        s, d = key
        kind = audit.proof.reconcile(
            inputs.quotes[key], inputs.quotes[s, previous[d]], receipts[key],
        ) if key in receipts else "missing"
        matched[kind] += repeat
    if (
        sum(comparison["counts"].values()) + len(missing) != len(weights)
        or sum(matched.values()) != sum(weights.values())
    ):
        raise ValueError("incomplete receipt attribution")
    row = dict(
        completed=completed, fills=trades, inferred=sum(weights.values()), unique=len(weights),
        weighted=matched, keys_sha256=replay.digest(sorted(weights.items())), **comparison,
    )
    if gaps:
        row["gaps"] = sorted(missing)
        row["gaps_sha256"] = replay.digest(row["gaps"])
    return row


def intervals(db, keys, cutoff):
    """A previous multi-session request can already supply the exact missing day."""
    symbols, dates = zip(*sorted(keys), strict=True)
    queries = db.execute("""
        WITH wanted AS (SELECT unnest(?) symbol, unnest(?) trade_date),
        sources AS (
            SELECT b.id,b.request_params,b.row_count,b.accepted_count,b.rejected_count,
                   b.source_type,v.id snapshot_id,v.row_hash,
                   json_extract_string(b.request_params,'$.symbol') symbol,
                   json_extract_string(b.request_params,'$.start_date')::DATE first_day,
                   json_extract_string(b.request_params,'$.end_date')::DATE last_day
            FROM raw.import_batch b LEFT JOIN raw.vendor_snapshot v ON v.batch_id=b.id
            WHERE b.source_name=? AND b.dataset=? AND b.status='success' AND b.finished_at<?
              AND json_extract_string(b.request_params,'$.frequency')='d'
        )
        SELECT s.id,s.request_params,s.row_count,s.accepted_count,s.rejected_count,s.source_type,
               s.snapshot_id,s.row_hash,s.symbol,s.first_day,s.last_day,
               list(w.trade_date ORDER BY w.trade_date)
        FROM sources s JOIN wanted w USING(symbol)
        WHERE first_day < last_day AND w.trade_date BETWEEN first_day AND last_day
        GROUP BY ALL ORDER BY s.id
    """, [list(symbols), list(dates), audit.proof.SOURCE, audit.proof.DATASET, cutoff]).fetchall()
    rows, evidence = {}, []
    for entry in queries:
        batch, params, count, accepted, rejected, kind, sid, sha, s, first, last, targets = entry
        request = audit.proof.Request(s, first, last, "d")
        meta = json.loads(params)
        n = db.execute(
            "SELECT count(*) FROM raw.vendor_snapshot WHERE batch_id=?", [batch],
        ).fetchone()[0]
        if (
            n != 1 or not sid or kind != "api" or accepted != count or rejected != 0
            or meta.get("research_scope") != "raw_only" or meta.get("pit_verified") is not False
            or any(meta.get(k) != v for k, v in request.parameters().items())
        ):
            raise ValueError("invalid multi-session batch")
        actual, observed, payload = audit.proof._read_receipt(db, request, sid, cutoff)
        keyed = {(s, date.fromisoformat(x["date"])): x for x in payload}
        if (
            actual != batch or len(keyed) != len(payload) or len(payload) != count
            or any((s, d) not in keyed for d in targets)
        ):
            raise ValueError("ambiguous or missing multi-session bar")
        selected = {k: v for k, v in keyed.items() if k in keys}
        rows, _ = audit.merge_evidence(rows, selected)
        evidence.append(dict(
            batch_id=batch, snapshot_id=sid, sha256=sha, observed=observed, hits=len(selected),
        ))
    return rows, evidence


def path():
    db = Path(settings.metadata_db_path).resolve(strict=True)
    if db != Path("data/stock_master.duckdb").resolve(strict=True):
        raise ValueError("unexpected control database")
    return db


def run(as_of=None, *, continuous_gaps=False):
    cutoff = as_of or datetime.now(UTC)
    if cutoff.utcoffset() is None:
        raise ValueError("aware evidence cutoff required")
    report = risk.read_archive((Path("data/backtests") / ARCHIVE).read_bytes(), ANCHOR)
    original = risk.read_archive(
        (Path("data/backtests") / paired.PREVIOUS).read_bytes(), paired.ANCHOR,
    )
    days = carry.verify_status()
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if (
        report["previous_sha256"] != paired.ANCHOR or report["version"] != paired.VERSION
        or report["market_sha256"] != replay.digest(files) or report["release"] != ref.RELEASE
        or report["status_sha256"] != carry.STATUS
    ):
        raise ValueError("unexpected market, replay or status evidence")
    groups = {
        label: requested(report["periods"][label], original["periods"][label], sessions)
        for label, sessions in (("continuous", days), ("recent", days[-240:]))
    }
    keys = {key for group in groups.values() for weights, _, _ in group.values() for key in weights}
    inputs, digest = quote_pairs(store, days, keys)
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("changed quote release")
    receipts, daily, targeted, overlap = audit.evidence(path(), audit.by_day(keys), cutoff)

    def coverage(rows, *, include_history=False):
        return {
            label: {
                name: reconcile(
                    days, inputs, rows, records, gaps=name == "trend" and (
                        label == "recent" or include_history
                    ),
                )
                for name, records in parts.items()
            } for label, parts in groups.items()
        }

    with duckdb.connect(path().as_posix(), read_only=True) as db:
        multi, batches = intervals(db, keys, cutoff)
    combined, common = audit.merge_evidence(receipts, multi)
    initial = coverage(receipts)
    initial["recent"]["trend"].pop("gaps")
    return dict(
        intervals=batches, interval_overlap=common, daily_and_single=initial,
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, ex_post=True, version=VERSION, replay_sha256=ANCHOR,
        release=ref.RELEASE, status_sha256=carry.STATUS, market_sha256=replay.digest(files),
        quotes_sha256=digest, as_of=cutoff.astimezone(UTC).isoformat(), daily=daily,
        targeted=targeted, overlap=overlap,
        coverage=coverage(combined, include_history=continuous_gaps),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    result = run(parser.parse_args().as_of)
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
