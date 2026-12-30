"""Resume valuation pages only when committed raw evidence identifies every byte."""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from app.database import incremental_files, sealed_lake
from app.repositories.raw import RawVendorSnapshotRepository
from app.services.valuation_history_collection import DATASET
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.incremental_catalog import atomic_receipt

_CLEANUP = ".verified-pages.json"


def lease(warm):
    lock = warm / "staging/valuation.lock"
    _safe(lock)
    return duckdb_write_lock(lock, timeout_seconds=0)


def _safe(path: Path):
    if path.resolve() != path.absolute() or path.is_symlink() or path.is_junction():
        raise ValueError("redirected valuation staging path")


def staged(staging, *, cleaning=False):
    """Do not open, replace or clean files other than this collector's page layout."""
    _safe(staging)
    folder = staging / "_pages"
    _safe(folder)
    if not staging.exists():
        return {}
    allowed = {folder, staging / _CLEANUP} if cleaning else {folder}
    if any(item not in allowed for item in staging.iterdir()):
        raise ValueError("unexpected valuation staging files")
    found = {}
    if folder.exists():
        for page in folder.iterdir():
            _safe(page)
            if not re.fullmatch(r"page_[0-9]{5}", page.name) or not page.is_dir():
                raise ValueError("unexpected valuation page directory")
            path = page / "data_0.parquet"
            _safe(path)
            if any(item != path for item in page.iterdir()):
                raise ValueError("unexpected valuation staging file")
            if path.exists():
                if not path.is_file() or path.stat().st_nlink != 1:
                    raise ValueError("unexpected linked valuation page")
                found[int(page.name[5:])] = digest(path)
    return found


def verified(db, staging, request, end_date):
    """Map page number to original batch and snapshot. Re-fetch missing receipts."""
    files = staged(staging)
    if not files:
        return {}
    if not files.keys() <= set(range(1, request["total_pages"] + 1)):
        raise ValueError("unexpected page outside current request")
    rows = RawVendorSnapshotRepository().page_captures(
        db, source="eastmoney", dataset=DATASET, end_date=end_date,
    )
    owners = {}
    for batch, snapshot in rows:
        params = batch.request_params or {}
        if any(params.get(key) != value for key, value in request.items()):
            continue
        payload = snapshot.raw_payload or {}
        page = payload.get("page")
        if (type(page) is not int or page not in files
                or payload.get("parquet_sha256") != files[page]
                or payload.get("filter") != request["filter"]
                or payload.get("endpoint") != request["report_name"]
                or payload.get("page_size") != request["page_size"]
                or payload.get("end_date") != str(end_date)
                or payload.get("row_count") != min(request["page_size"],
                    request["total_rows"] - (page - 1) * request["page_size"])
                or payload.get("response_sha256") != snapshot.row_hash
                or not re.fullmatch("[0-9a-f]{64}", snapshot.row_hash or "")):
            continue
        try:
            stamp = datetime.fromisoformat(payload.get("fetched_at_utc", ""))
        except (ValueError, TypeError):
            continue
        if stamp.utcoffset() != timedelta(0):
            continue
        owners[page] = (batch.id, snapshot.id, files[page])
    return owners


def proof(staging, owners, pages):
    files = staged(staging)
    if (set(owners) != set(range(1, pages + 1))
            or files != {page: owner[2] for page, owner in owners.items()}):
        raise ValueError("unverified valuation pages")
    return {"sha256": sealed_lake.fingerprint(files),
            "sources": [list(owners[page][:2]) for page in sorted(owners)]}


def cleanup(warm, tag, expected):
    root = warm / "staging" / incremental_files.tag_name(tag)
    if not root.exists():
        return
    files = staged(root, cleaning=True)
    plan = root / _CLEANUP
    _safe(plan)
    if not any(root.iterdir()):
        root.rmdir()
        return
    if plan.exists():
        if not plan.is_file() or plan.stat().st_nlink != 1:
            raise ValueError("unexpected valuation cleanup plan")
        original = {int(k): v for k, v in json.loads(plan.read_bytes()).items()}
    else:
        original = files
    if (sealed_lake.fingerprint(original) != expected["sha256"]
            or not files.items() <= original.items()):
        raise ValueError("valuation staging changed before cleanup")
    # If cleanup itself is interrupted, the published digest must still prove
    # every surviving page. Never accept a new set from the staging directory.
    if not plan.exists():
        # Keep interrupted temporary files outside the strict page inventory.
        atomic_receipt(plan, original, staging=root.parent)
    pages = root / "_pages"
    if pages.exists():
        for directory in sorted(pages.iterdir()):
            (directory / "data_0.parquet").unlink(missing_ok=True)
            directory.rmdir()
        pages.rmdir()
    plan.unlink()
    root.rmdir()
