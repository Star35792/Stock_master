"""Inspect the reviewed ETF source set, store only raw receipts, or replay it offline."""

import argparse
import json

from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.ingest import industry_etf_evidence as evidence, industry_etf_sources as sources
from scripts.ingest.industry_etf_contract import SOURCE_HASH, SYMBOLS
from scripts.ingest.industry_etf_market import load_market
from scripts.ingest.industry_etf_review import disclosures, prices


def _collect(*, store):
    days, packets, receipts = evidence.archive()
    reused = bool(packets)
    if not packets:
        # All HTTP work precedes the main writer lock. Only a complete, pinned set can enter.
        packets = sources.collect()
    evidence.verify_packets(packets)
    if store and not reused:
        lock = evidence.path().parent / "duckdb_write.lock"
        with duckdb_write_lock(lock, timeout_seconds=10):
            with evidence.control(write=True) as conn:
                written = evidence.append(conn, packets)
            confirmed_days, packets, receipts = evidence.archive()
            if days != confirmed_days or receipts != written:
                raise RuntimeError("raw ETF receipts changed on reconnect")
    totals = dict(quote_days=0, actions=0, suspended=0)
    for symbol in SYMBOLS:
        group = {p.source: p for p in packets if p.key[0] == symbol}
        _, _, _, events, halted = disclosures(symbol, group, days)
        totals["quote_days"] += len(prices(symbol, group, days, halted)[sources.SSE])
        totals["actions"] += len(events)
        totals["suspended"] += len(halted)
    return dict(
        **totals, raw_only=True, stored=bool(receipts), reused=reused,
        source_set_sha256=SOURCE_HASH, canonical_bytes=sum(map(sources.size, packets)),
        snapshots=len(packets), batch_ids=[r.batch_id for r in receipts],
        snapshot_ids=[r.snapshot_id for r in receipts],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--store", action="store_true", help="Append the frozen raw set once")
    mode.add_argument("--verify", action="store_true", help="Rebuild in RAM without network")
    args = parser.parse_args()
    if args.verify:
        market = load_market()
        result = dict(
            days=len(market.days), quote_days=len(market.bars), suspended=len(market.suspended),
            actions=len(market.events), market_sha256=market.sha256,
            evidence_sha256=market.evidence_sha256,
        )
    else:
        result = _collect(store=args.store)
    print(json.dumps(dict(**result, research_only=True, pit_verified=False), sort_keys=True))


if __name__ == "__main__":
    main()
