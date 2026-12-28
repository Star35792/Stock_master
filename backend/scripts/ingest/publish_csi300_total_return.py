"""Validate pinned CSI receipts offline. Pass --publish to write market under the domain lock."""

import argparse
import json
from base64 import b64decode
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.repositories.market import index_history as repo
from app.repositories.raw.vendor_snapshot import RawVendorSnapshotRepository
from app.services import csi300_history as history
from app.services.job_logging import logged_job
from app.utils.duckdb_write_lock import duckdb_write_lock

D = Decimal
ENDPOINT = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
PROBE = "csindex_index_perf_probe"
HISTORY = "csindex_total_return_history"
PRICE_RECEIPT = (20737, 18244)
PRICE_SHA = "2a047b2a76c2dce318e32e4cfed7b9260407ce8f6ed0a50853b4c81779cd061a"
# 20741 included a holiday. All 2018 points come from 20750 and 20751 instead.
RECEIPTS = (
    (20738, 18245), (20740, 18247), (20742, 18249), (20743, 18250),
    (20744, 18251), (20745, 18252), (20746, 18253), (20747, 18254),
    (20748, 18255), (20749, 18256), (20750, 18257), (20751, 18258),
)
RECEIPTS_SHA = "d8b8525af317192eda849d8e1fcaf13b56f32dba094b90b4eb89a2256d0447b2"


def receipt(db: Session, ids, days: list[date]):
    batch_id, snapshot_id = ids
    batch, snap = RawVendorSnapshotRepository().get_capture_references(
        db, batch_id=batch_id, snapshot_id=snapshot_id,
    )
    dataset = PROBE if ids in (PRICE_RECEIPT, RECEIPTS[0]) else HISTORY
    if (
        not batch or not snap or batch.id != batch_id or snap.id != snapshot_id
        or snap.batch_id != batch_id or batch.source_type != "api"
        or batch.source_name != history.SOURCE or snap.source_name != history.SOURCE
        or batch.dataset != dataset or snap.dataset != dataset
        or (batch.status, batch.row_count, batch.accepted_count, batch.rejected_count)
        != ("success", 1, 1, 0) or batch.error_message or not batch.finished_at
    ):
        raise ValueError(f"invalid CSI receipt {ids}")
    envelope = snap.raw_payload
    data = history.canonical(envelope)
    fingerprint = sha256(data).hexdigest()
    params = batch.request_params
    seen = params["observed_at_utc"]
    started = datetime.fromisoformat(params["started_at_utc"])
    received = datetime.fromisoformat(seen)
    expected = dict(
        snapshot_id=snapshot_id, origin_batch_id=batch_id, inserted=True,
        sha256=fingerprint, bytes=len(data),
    )
    if (
        not started.tzinfo or not received.tzinfo
        or not started <= batch.started_at <= received <= batch.finished_at
        or params["scope"] != "raw_only" or params["pit_verified"] is not False
        or params["market_published"] is not False or params["raw_snapshot_refs"] != [expected]
        or snap.row_hash != fingerprint or set(envelope) != {"request", "response"}
        or (ids == PRICE_RECEIPT and fingerprint != PRICE_SHA)
    ):
        raise ValueError(f"invalid CSI lineage {ids}")
    req, response = envelope["request"], envelope["response"]
    code = "000300" if ids == PRICE_RECEIPT else history.CODE
    start, end = date.fromisoformat(req["startDate"]), date.fromisoformat(req["endDate"])
    requested = [d for d in days if start <= d <= end]
    if (
        req != params["request"] or req != dict(
            endpoint=ENDPOINT, indexCode=code,
            startDate=start.strftime("%Y%m%d"), endDate=end.strftime("%Y%m%d"),
        )
        or not requested or start != requested[0] or end != requested[-1]
        or end != snap.snapshot_date or end >= received.astimezone(UTC).date()
    ):
        raise ValueError(f"invalid CSI request {ids}")
    body = b64decode(response["body_base64"], validate=True)
    if (
        response["status"] != 200 or not 0 < len(body) <= 500_000
        or sha256(body).hexdigest() != response["body_sha256"]
    ):
        raise ValueError(f"invalid CSI body {ids}")
    payload = history.decode(body.decode("utf-8"))
    rows = payload.get("data")
    if (
        payload.get("success") is not True or payload.get("code") != "200"
        or not isinstance(rows, list)
        or [row["tradeDate"] for row in rows] != [d.strftime("%Y%m%d") for d in requested]
    ):
        raise ValueError(f"unexpected CSI dates or status {ids}")
    return (batch_id, snapshot_id, fingerprint, seen), list(zip(requested, rows, strict=True))


def number(value) -> Decimal:
    if type(value) not in (Decimal, int) or not D(value).is_finite():
        raise ValueError("invalid numeric quote")
    return D(value)


def stage(db: Session, prices: dict[date, Decimal]):
    """Verify the price probe and all return receipts before accepting any point."""
    days = list(prices)
    _, control = receipt(db, PRICE_RECEIPT, days)
    if len(control) != 5 or any(
        row["indexCode"] != "000300" or row["indexNameEnAll"] != "CSI 300 Index"
        or number(row["close"]) != prices[d] for d, row in control
    ):
        raise ValueError("CSI price probe changed")
    pins, points, facts = [], {}, {}
    for ids in RECEIPTS:
        pin, rows = receipt(db, ids, days)
        pins.append(pin)
        for index, (day, row) in enumerate(rows):
            if (
                day in points or row["indexCode"] != history.CODE
                or row["indexNameCnAll"] != "沪深300全收益指数"
                or row["indexNameEnAll"] != "CSI 300 Total Return Index"
                or row["indexNameCn"] != "300收益" or row["indexNameEn"] != "CSI 300 TRI"
                or number(row["consNumber"]) != 300 or number(row["tradingVol"]) <= 0
                or number(row["tradingValue"]) <= 0
            ):
                raise ValueError(f"unexpected or duplicated return observation {day}")
            value = history.positive(str(number(row["close"])))
            attrs = {**history.FLAGS, **dict(zip(history.LINEAGE, (*pin, index), strict=True))}
            points[day] = (
                day, history.SOURCE, history.CODE, None, None,
                format(value, ".10f"), history.canonical(attrs).decode("utf-8"),
            )
            facts[day] = number(row["change"]), number(row["changePct"])
    if sha256(history.canonical(pins)).hexdigest() != RECEIPTS_SHA:
        raise ValueError("unexpected raw receipts")
    ordered = [points[d] for d in sorted(points)]
    levels = history.validate(ordered, days)
    for earlier, later in pairwise(days):
        change, percent = facts[later]
        ret = levels[later]/levels[earlier]-1
        diff = ret - (prices[later]/prices[earlier]-1)
        if (
            abs(levels[later]-levels[earlier]-change) > D("0.01")
            or abs(100*ret-percent) > D("0.01") or not D("-0.00001") <= diff <= D("0.003")
        ):
            raise ValueError(f"CSI daily change mismatch {later}")
    return ordered


def check(db: Session, *, publish=False) -> dict:
    prices = history.price_control(db)
    rows = stage(db, prices)
    prior = repo.dataset_history(db, history.DATASET)
    if prior:
        history.validate(prior, list(prices))
    added = 0
    if publish and not prior:
        records = [
            dict(
                snapshot_date=d, dataset=history.DATASET, source_name=source, item_key=item,
                symbol=symbol, rank=rank, level_text=value, attributes=history.decode(attrs),
            ) for d, source, item, symbol, rank, value, attrs in rows
        ]
        repo.insert_levels(db, records)
        added = len(records)
    if publish or prior:
        history.verified_history(db)
    return dict(
        dataset=history.DATASET, first=str(history.FIRST), last=str(history.LAST),
        price_sha256=history.PRICE_HASH, levels_sha256=history.LEVEL_HASH,
        price_observations_sha256=history.PRICE_OBSERVATIONS,
        daily_provenance_sha256=history.HISTORY_HASH, receipts_sha256=RECEIPTS_SHA,
        validated=len(rows), existing=len(prior), inserted=added, dry_run=not publish,
        research_only=True, pit_verified=False,
    )


def publish_logged(db: Session) -> dict:
    with logged_job(
        db, job_name="publish_csi300_total_return", job_type="normalize",
        metadata=dict(
            dataset=history.DATASET, raw_refs=[PRICE_RECEIPT, *RECEIPTS],
            receipts_sha256=RECEIPTS_SHA, research_only=True, pit_verified=False,
        ),
    ) as job:
        result = check(db, publish=True)
        job.rows_read = len(RECEIPTS)+1
        job.rows_inserted = result["inserted"]
        job.metadata_ = {**job.metadata_, **result}
        result["job_id"] = job.id
    return result


def run(*, publish=False) -> dict:
    path = Path(settings.metadata_db_path).resolve(strict=True)
    lock = duckdb_write_lock(path.parent/"duckdb_write.lock", timeout_seconds=10)
    with lock if publish else nullcontext():
        engine = create_engine(
            "duckdb:///"+path.as_posix(), connect_args={"read_only": not publish},
            hide_parameters=True,
        )
        try:
            with Session(engine) as db:
                if not publish:
                    return check(db)
                return publish_logged(db)
        finally:
            engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="insert the verified series once")
    print(json.dumps(run(publish=parser.parse_args().publish), sort_keys=True))
