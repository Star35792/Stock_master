"""Archive H00922 receipts once. --sha256 replays them offline in a fresh in-memory DuckDB."""

import argparse
import json
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from importlib import import_module
from itertools import groupby
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.repositories.market import index_history as repo
from app.services import csi_dividend_capture as raw, csi_dividend_history as history
from app.services.csi300_history import FLAGS, LINEAGE, SOURCE, canonical, decode, positive
from app.services.csi_dividend_history import CODE, DATASET, PRICE
from app.services.job_logging import logged_job
from scripts.ingest import csi_dividend_receipt as receipt
from scripts.ingest.publish_csi300_total_return import number

NAMES = {
    PRICE: ("中证红利指数", "中证红利", "CSI Dividend Index", "CSI Dividend"),
    CODE: ("中证红利全收益指数", "中红收益", "CSI Dividend Total Return Index", "CSI Dividend TRI"),
}
# Retain every exception to the former CSI 300 sample's 30 bp diagnostic for review.
REVIEW = (
    "20210618",
    "20220629",
    "20220708",
    "20220715",
    "20230717",
    "20240614",
    "20240712",
    "20250613",
    "20250625",
)


def _quote(row, code, previous):
    names = tuple(
        row[k] for k in ("indexNameCnAll", "indexNameCn", "indexNameEnAll", "indexNameEn")
    )
    if (
        row["indexCode"] != code
        or names != NAMES[code]
        or number(row["consNumber"]) != 100
        or number(row["tradingVol"]) <= 0
        or number(row["tradingValue"]) <= 0
        or (code == CODE and any(row[k] is not None for k in ("open", "high", "low")))
    ):
        raise ValueError("unexpected CSI dividend identity or activity")
    close = positive(str(number(row["close"])))
    change, pct = (Fraction(number(row[k])) for k in ("change", "changePct"))
    ret = 0
    if previous is not None:
        delta = Fraction(close) - Fraction(previous)
        ret = delta / Fraction(previous)
        if abs(delta - change) > Fraction(1, 100) or abs(100 * ret - pct) > Fraction(1, 100):
            raise ValueError("CSI dividend change mismatch")
    return close, ret


def stage(days, packets):
    rows, exceptions, previous = [], [], {}
    for year, window in groupby(days, key=lambda d: d.year):
        for index, day in enumerate(window):
            facts, returns = {}, {}
            for code in (PRICE, CODE):
                pin, observations = packets[year, code]
                quote = observations[index]
                previous[code], returns[code] = _quote(quote, code, previous.get(code))
                facts[code] = dict(zip(LINEAGE, (*pin, index), strict=True))
            price, total = (packets[year, k][1][index] for k in (PRICE, CODE))
            if any(price[k] != total[k] for k in ("tradingVol", "tradingValue")):
                raise ValueError("CSI dividend price/return activity mismatch")
            bp = 10000 * (returns[CODE] - returns[PRICE])
            if bp < Fraction(-1, 10) or bp > 30:
                exceptions.append(total["tradeDate"])
            control = dict(code=PRICE, close=format(previous[PRICE], ".10f"), **facts[PRICE])
            meta = canonical(dict(**FLAGS, **facts[CODE], price=control)).decode()
            rows.append((day, SOURCE, CODE, None, None, format(previous[CODE], ".10f"), meta))
    if tuple(exceptions) != REVIEW:
        raise ValueError("different CSI dividend price/return exceptions")
    return rows


def check(db: Session, *, capture=False, publish=None) -> dict:
    if capture and publish is not None:
        raise ValueError("capture and publication must be separate")
    days = history.calendar(db)
    packets, raw_added = raw.receipts(db, days, capture=capture)
    rows = stage(days, packets)
    _, levels, seal = history.validate(rows, days)
    if publish is not None and publish != seal:
        raise ValueError("reviewed CSI dividend provenance does not match")
    prior = repo.dataset_history(db, DATASET)
    added = 0
    if publish is not None and not prior:
        records = [
            dict(
                snapshot_date=day,
                dataset=DATASET,
                source_name=source,
                item_key=item,
                symbol=symbol,
                rank=rank,
                level_text=value,
                attributes=decode(attrs),
            )
            for day, source, item, symbol, rank, value, attrs in rows
        ]
        repo.insert_levels(db, records)
        added = len(records)
    if added or prior:
        history.verified_history(db, provenance_sha256=seal)
    return dict(
        dataset=DATASET,
        first=str(days[0]),
        last=str(days[-1]),
        validated=len(rows),
        existing=len(prior),
        inserted=added,
        capture=capture,
        dry_run=publish is None and not capture,
        raw_inserted=raw_added,
        raw_refs=[list(packets[k][0]) for k in sorted(packets)],
        review_dates=list(REVIEW),
        levels_sha256=history.LEVEL_HASH,
        price_sha256=history.PRICE_HASH,
        provenance_sha256=seal,
        first_close=str(levels[days[0]]),
        last_close=str(levels[days[-1]]),
        research_only=True,
        pit_verified=False,
    )


def logged(db: Session, *, capture=False, publish=None):
    raw.require_memory(db)
    mode = "capture" if capture else "publish"
    with logged_job(
        db,
        job_name=f"{mode}_csi_dividend_total_return",
        job_type="import" if capture else "normalize",
        metadata=dict(dataset=DATASET, research_only=True, pit_verified=False),
    ) as job:
        result = check(db, capture=capture, publish=publish)
        job.rows_read = len(result["raw_refs"])
        job.rows_inserted = result["raw_inserted"] if capture else result["inserted"]
        job.metadata_ = {**job.metadata_, **result}
        result["job_id"] = job.id
    return result


def _control(connection, _record):
    """Use the current control guards without importing the application's global engine."""
    cursor = connection.cursor()
    try:
        cursor.execute("SET TimeZone='UTC'")
        try:
            binding = import_module("app.database.lake_binding")
        except ModuleNotFoundError as exc:
            if exc.name != "app.database.lake_binding":
                raise
        else:
            binding.validate_control(cursor)
    finally:
        cursor.close()


def _calendar():
    path = Path(settings.metadata_db_path).resolve(strict=True)
    if any((path.parent / name).exists() for name in (".retiring-131", ".retiring-v3")):
        raise ValueError("control layout transition is in progress")
    engine = create_engine(
        "duckdb:///" + path.as_posix(),
        connect_args={"read_only": True},
        hide_parameters=True,
    )
    try:
        event.listen(engine, "connect", _control)
        with Session(engine) as db:
            return history.calendar(db)
    finally:
        engine.dispose()


def _record(stream):
    doc = dict(
        version=receipt.VERSION,
        started_at_utc=datetime.now(UTC).isoformat(),
        research_only=True,
        pit_verified=False,
        status="failed",
    )
    try:
        days = _calendar()
        doc["calendar_sha256"] = receipt.calendar_hash(days)
        with receipt.memory(days) as db:
            try:
                captured = logged(db, capture=True)
                seal = check(db)["provenance_sha256"]
                if captured["provenance_sha256"] != seal:
                    raise ValueError("CSI dividend receipts changed after capture")
                logged(db, publish=seal)
                doc["provenance_sha256"] = seal
            finally:
                db.rollback()
                doc.update(receipt.evidence(db))
        doc["status"] = "success"
    except BaseException as exc:
        doc["error"] = type(exc).__name__
        raise
    finally:
        doc["finished_at_utc"] = datetime.now(UTC).isoformat()
        file_hash = receipt.write(stream, doc)
    return file_hash


def _offline(path, receipt_sha256):
    doc = receipt.read(path, receipt_sha256)
    days = _calendar()
    with receipt.memory(days) as db:
        receipt.restore(db, doc, days, len(raw.BODY_SHA) * 2)
        seal = doc["provenance_sha256"]
        result = check(db, publish=seal)
        db.commit()
        series = history.verified_history(db, provenance_sha256=seal)
    result.update(
        calendar_sha256=doc["calendar_sha256"],
        receipt_sha256=receipt_sha256,
        receipt_path=str(path),
        persistent_market=False,
    )
    return result, series


def get_history(path, receipt_sha256: str):
    """Return only verified market closes in (000922 price, H00922 gross) order."""
    return _offline(Path(path), receipt_sha256)[1]


def run(*, capture=False, sha256_hex=None):
    if bool(capture) == (sha256_hex is not None):
        raise ValueError("choose capture or supply the audited receipt SHA-256")
    path = receipt.PATH
    created = False
    if capture:
        if path.exists():
            with path.open("rb") as stream:
                sha256_hex = sha256(stream.read(receipt.LIMIT)).hexdigest()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                sha256_hex = _record(stream)
            created = True
    result, _ = _offline(path, sha256_hex)
    return dict(**result, created_receipt=created, externally_pinned=not capture)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--capture", action="store_true", help="archive once or inspect existing file"
    )
    mode.add_argument("--sha256", dest="sha256_hex", help="verify against the audited file hash")
    print(json.dumps(run(**vars(parser.parse_args())), sort_keys=True))
