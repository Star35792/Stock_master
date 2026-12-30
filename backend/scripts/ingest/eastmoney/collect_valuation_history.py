"""Sweep Eastmoney valuation history into the research warm layer.

The sweep publishes one new warm-layer release that carries
``research/valuation_history`` and inherits every other table from its
parent.  Page-level evidence (request parameters, response hash, row count,
fetch time) is written to the control plane so the sweep is auditable; the
multi-million-row detail stays in Parquet.

The gated rows are compared with the verified parent. Only changes reach
the release. The summary appears after file and catalog verification.

An interrupted sweep resumes: each page is staged as Parquet as soon as it
arrives, and a rerun reuses the staged pages instead of re-downloading them.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

import duckdb

from app.config.settings import settings
from app.database import incremental_files
from app.database.session import SessionLocal, initialize_database
from app.models.raw import RawVendorSnapshot
from app.repositories.raw import RawDailyBarImportRepository
from app.repositories.warm_layer import _MAX_RELEASE_DEPTH, WarmLayerStore
from app.services.valuation_history_collection import (
    DATASET,
    PAGE_SIZE,
    CollectionResult,
    PageEvidence,
    ValuationHistoryCollector,
    evidence_hash,
    now_iso,
)
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance import (
    export_warm_layer as export,
    valuation_staging as pages,
    warm_publication as publication,
)
from scripts.maintenance.control_archive_checks import digest

_RELEASE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def _control_write():
    return duckdb_write_lock(Path(settings.metadata_db_path).parent / "duckdb_write.lock")


def _release_tag(start_date: date, end_date: date) -> str:
    """Build a sortable release tag for the sweep."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return f"{stamp}-valhist-{start_date:%Y%m%d}-{end_date:%Y%m%d}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", required=True, type=date.fromisoformat)
    parser.add_argument("--end-date", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--warm-root",
        default=None,
        help="Warm-layer root (defaults to the configured root).",
    )
    parser.add_argument(
        "--base-release-tag",
        default=None,
        help="Parent release to inherit from (defaults to the latest release).",
    )
    parser.add_argument(
        "--release-tag",
        default=None,
        help="Release tag to publish under (defaults to a generated tag).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="Concurrent page requests (default 8).",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse the pages already staged for this release tag.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and gate the data without publishing a release.",
    )
    args = parser.parse_args()

    if args.start_date > args.end_date:
        parser.error("--start-date must not be after --end-date")

    collector = ValuationHistoryCollector(concurrency=args.concurrency)
    store = WarmLayerStore(args.warm_root)
    base_tag = args.base_release_tag or store.latest_release_tag
    if base_tag is None:
        raise SystemExit("no warm-layer release available to inherit from")
    release_tag = args.release_tag or _release_tag(args.start_date, args.end_date)
    if not _RELEASE_TAG.fullmatch(base_tag) or base_tag in {".", ".."}:
        raise SystemExit(f"invalid parent release tag: {base_tag}")
    if not _RELEASE_TAG.fullmatch(release_tag) or release_tag in {".", ".."}:
        raise SystemExit(f"invalid release tag: {release_tag}")
    incremental_files.tag_name(release_tag)
    if not store._release_is_complete(base_tag):
        raise SystemExit(f"parent release is incomplete: {base_tag}")
    if len(store.release_lineage(base_tag)) >= _MAX_RELEASE_DEPTH:
        raise SystemExit("warm release lineage is at capacity; publish a verified snapshot first")

    warm_root = store.warm_root
    with pages.lease(warm_root):
        published = warm_root / "exported" / release_tag
        if published.exists():
            raise SystemExit(f"release already exists; refusing to overwrite: {published}")
        staging = warm_root / "staging" / release_tag
        if pages.staged(staging) and not args.resume:
            raise SystemExit("valuation pages already staged; specify --resume or a new tag")
        pages_dir = staging / "_pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        with _control_write():
            initialize_database()
        with tempfile.TemporaryDirectory(dir=warm_root / "staging", prefix=".prices-") as temp:
            return _run_sweep(
                args=args, collector=collector, store=store, base_tag=base_tag,
                release_tag=release_tag, staging=staging, pages_dir=pages_dir,
                warm_root=warm_root, trusted_parquet=Path(temp) / "trusted.parquet",
            )


def _run_sweep(
    *,
    args: argparse.Namespace,
    collector: ValuationHistoryCollector,
    store: WarmLayerStore,
    base_tag: str,
    release_tag: str,
    staging: Path,
    pages_dir: Path,
    warm_root: Path,
    trusted_parquet: Path,
) -> int:
    """Fetch, gate and publish one valuation-history sweep."""
    with store.connect(release_tag=base_tag, read_only=True, attach_control=False) as trusted:
        trusted_count = collector.export_trusted_closes(
            trusted, start_date=args.start_date, end_date=args.end_date,
            output_path=trusted_parquet,
        )
    if not trusted_count:
        raise SystemExit("no trusted daily bars in the requested window")

    result = CollectionResult(
        start_date=args.start_date,
        end_date=args.end_date,
        row_count=0,
        trading_days=0,
        pages_fetched=0,
    )

    totals = collector.page_total(start_date=args.start_date, end_date=args.end_date)
    request = {
        "endpoint": "https://datacenter-web.eastmoney.com/api/data/v1/get",
        "report_name": "RPT_VALUEANALYSIS_DET",
        "sort_columns": "TRADE_DATE,SECURITY_CODE", "sort_types": "1,1",
        "filter": f"(TRADE_DATE>='{args.start_date}')(TRADE_DATE<='{args.end_date}')",
        "page_size": PAGE_SIZE,
        "pit_verified": False,
        "publication_scope": "research_warm_layer",
        "release_tag": release_tag,
        "base_release_tag": base_tag,
        "parent_sha256": digest(store.release_path(base_tag) / "export_summary.json"),
        "total_rows": totals[0], "total_pages": totals[1],
    }
    raw_repo = RawDailyBarImportRepository()
    with SessionLocal() as db:
        owners = pages.verified(db, staging, request, args.end_date) if args.resume else {}
        if owners:
            print(f"resuming: {len(owners)} verified pages")
        batch_no = f"valhist_{release_tag[:34]}-{uuid4().hex[:16]}"
        with _control_write():
            batch = raw_repo.create_batch(
                db, batch_no=batch_no, source_name="eastmoney", source_type="api",
                dataset=DATASET, request_params={**request, "requested_at_utc": now_iso()},
            )
            db.commit()

        for page, items, raw_text, fetched_at in collector.iter_captures(
            start_date=args.start_date, end_date=args.end_date,
            skip_pages=frozenset(owners), totals=totals,
        ):
            response_sha = evidence_hash(raw_text)
            rows = collector.build_rows(items, observed_at=fetched_at)
            if any(not args.start_date <= row["trade_date"] <= args.end_date for row in rows):
                raise ValueError("valuation response outside requested dates")
            path = collector.write_parquet(rows, output_dir=pages_dir / f"page_{page:05d}")
            sha = digest(path)
            snapshot = RawVendorSnapshot(
                batch_id=batch.id, source_name="eastmoney", dataset=DATASET,
                snapshot_date=args.end_date, row_hash=response_sha,
                raw_payload={
                    "page": page, "start_date": str(args.start_date),
                    "end_date": str(args.end_date),
                    "fetched_at_utc": fetched_at, "endpoint": request["report_name"],
                    "filter": request["filter"], "page_size": PAGE_SIZE, "row_count": len(items),
                    "response_bytes": len(raw_text.encode()), "response_sha256": response_sha,
                    "parquet_sha256": sha,
                },
            )
            with _control_write():
                db.add(snapshot)
                db.commit()
            owners[page] = (batch.id, snapshot.id, sha)
            result.pages_fetched += 1
            result.evidence.append(
                PageEvidence(page=page, row_count=len(items), response_sha256=response_sha,
                             fetched_at=fetched_at, start_date=args.start_date,
                             end_date=args.end_date, page_size=PAGE_SIZE)
            )
        receipt = pages.proof(staging, owners, totals[1])

        # The gates run in SQL: three million rows must not travel through
        # Python to be compared against the trusted closes.
        gates = collector.evaluate_gates_in_sql(
            pages_dir=pages_dir,
            trusted_closes_parquet=trusted_parquet,
        )
        result.gates.extend(gates)
        accepted_dates = [gate.trade_date for gate in gates if gate.accepted]
        accepted_count = sum(gate.accepted_rows for gate in gates if gate.accepted)
        total_rows = sum(gate.supplier_rows for gate in gates)
        if total_rows != totals[0]:
            raise ValueError("valuation page row count changed before publication")

        result.row_count = accepted_count
        result.trading_days = len(accepted_dates)

        with _control_write():
            raw_repo.finish_batch(
                db,
                batch,
                status="success" if accepted_dates else "failed",
                row_count=total_rows,
                accepted_count=accepted_count,
                rejected_count=total_rows - accepted_count,
                error_message=None
                if accepted_dates
                else "every trading day failed the acceptance gates",
            )
            db.commit()

    if not accepted_dates:
        print(json.dumps({"ok": False, "reason": "no day passed the gates"}))
        pages.cleanup(warm_root, release_tag, receipt)
        return 1

    target_dir = warm_root / "exported" / release_tag / "research/valuation_history"
    summary = {
        "release_tag": release_tag,
        "base_release_tag": base_tag,
        "partial_release": True,
        "accepted_rows": accepted_count,
        "batch_no": batch_no,
        "valuation_pages": receipt,
        "tables": [
            {
                "schema": "research",
                "table": "valuation_history",
                "row_count": accepted_count,
                "min_date": min(accepted_dates).isoformat(),
                "max_date": max(accepted_dates).isoformat(),
                "output_dir": str(target_dir),
            }
        ],
        "all_ok": True,
        "notes": [
            "partial release; unlisted tables inherit from base_release_tag",
            "research namespace: late observation of historical dates, "
            "pit_verified=false on every row",
            "PB_MRQ is captured but not point-in-time (switches on the "
            "reporting period end); do not use it for factor evidence",
        ],
        "gates": {
            "trading_days_seen": len(result.gates),
            "trading_days_accepted": result.trading_days,
            "pages_fetched": result.pages_fetched,
            "rejected": [
                {
                    "trade_date": gate.trade_date.isoformat(),
                    "reason": gate.reason,
                    "price_match_rate": str(gate.price_match_rate),
                    "universe_coverage": str(gate.universe_coverage),
                }
                for gate in result.rejected_days
            ],
        },
    }
    pages.proof(staging, owners, totals[1])
    query = collector.accepted_query(pages_dir=pages_dir, accepted_dates=accepted_dates)
    _publish_gated(
        warm_root, summary, query, dry_run=args.dry_run, current=args.base_release_tag is None,
    )
    pages.cleanup(warm_root, release_tag, receipt)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _publish_gated(warm_root, summary, query, *, dry_run=False, current=True):
    with duckdb.connect(config={"threads": 2}) as con:
        con.execute("CREATE SCHEMA research")
        con.execute(f"CREATE VIEW research.valuation_history AS {query}")
        accepted, valid = con.execute("""
            SELECT count(*), bool_and(pit_verified IS FALSE AND observed_at IS NOT NULL)
            FROM research.valuation_history
        """).fetchone()
        if accepted != summary["accepted_rows"] or not valid:
            raise ValueError("invalid gated valuation observations")
        if dry_run:
            summary["dry_run"] = True
            return
        summary["tables"] = []
        tag, parent = summary["release_tag"], summary["base_release_tag"]
        with publication.draft(warm_root / "exported", tag, parent, current=current) as release:
            export.write_table(
                con, release, summary, "research", "valuation_history", "trade_date",
                origin="eastmoney.RPT_VALUEANALYSIS_DET",
            )
            publication.publish(release, summary)


if __name__ == "__main__":
    raise SystemExit(main())
