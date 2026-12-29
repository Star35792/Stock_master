"""Two issuer PDFs for post-event research. Only --store may append to the main raw schema."""

import argparse
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D

from sqlalchemy import String, cast, select

from app.models.market import (
    AlternativeDataSnapshot as Snapshot,
    CorporateAction,
    Security,
    SecurityStatusEvent,
    TradingCalendar,
)
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI
from scripts.ingest.advance_510300_research_market import _body
from scripts.ingest.collect_002013_exchange import Receipt, _control, _memory, _utc, digest
from scripts.ingest.collect_510300_research_evidence import canonical_evidence, store
from scripts.ingest.sz_grant_contract import (
    ACTIONS,
    ISSUES,
    SOURCE_HASH,
    packet,
    verify,
)

RAW = "stock_sz_grant_evidence_v1"
MARKET = "stock_sz_grant_observation_v1"
SOURCE = "cninfo_sz_grants"
PREFIX = "szgrant"
COUNT, MAX_BYTES = 2, 309_000


@dataclass(frozen=True, slots=True)
class Grant:
    symbol: str
    disclosed: date
    record_date: date
    ex_date: date
    payment_date: date
    listed_date: date
    cash_per_share: D
    transfer_ratio: D
    base: int
    unrestricted: int
    action: tuple
    receipt: Receipt
    controls_sha256: str
    sha256: str
    research_only: bool = True
    pit_verified: bool = False


def _controls(db):
    """Require the exact known rounded rows, dated listings, calendars and normal status."""
    controls = {}
    for x in ISSUES:
        i, c, s, a = Security, TradingCalendar, SecurityStatusEvent, CorporateAction
        identity = db.execute(select(
            i.symbol, i.raw_symbol, i.name, i.exchange, i.currency, i.security_type, i.list_date,
            i.delist_date, i.source_name,
        ).where(i.symbol == x.symbol)).one_or_none()
        calendar = tuple(db.execute(select(
            c.exchange, c.trade_date, c.is_open, c.source_name,
        ).where(
            c.exchange.in_(("SH", "SZ")), c.trade_date.in_(x.days),
        ).order_by(c.exchange, c.trade_date).limit(7)))
        statuses = tuple(db.execute(select(
            s.symbol, s.trade_date, s.status, s.source_name, s.source_type, s.batch_id,
        ).where(s.symbol == x.symbol, s.trade_date.in_(x.days)).order_by(s.trade_date).limit(4)))
        amounts = (a.cash_dividend, a.bonus_share_ratio, a.transfer_share_ratio,
                   a.rights_issue_ratio, a.rights_issue_price, a.split_ratio)
        rows = db.execute(select(
            a.id, a.symbol, a.ex_date, a.action_type, *(cast(f, String) for f in amounts),
            a.source_name, a.record_date, a.payment_date, a.source_event_id,
        ).where(a.symbol == x.symbol, a.ex_date.between(x.record, x.ex)).limit(2))
        actions = tuple(
            (*r[:4], *(D(v) if v is not None else None for v in r[4:10]), *r[10:]) for r in rows
        )
        if (
            identity != x.identity or calendar != x.calendar or statuses != x.statuses
            or actions != (x.action,)
        ):
            raise ValueError(f"changed identity, sessions, status or action for {x.symbol}")
        controls[x.key] = x.controls_sha256
    return controls


def _receipt(x, row, batch):
    doc, params = x.doc, batch.request_params
    if not isinstance(params, dict):
        raise ValueError("missing grant request metadata")
    observed = _utc(params.get("observed_at_utc"))
    captured = _utc(params.get("downloaded_at_utc"))
    expected = dict(
        symbol=x.symbol, scope="raw_only", endpoint=doc.url, response_sha256=doc.packet_sha256,
        downloaded_at_utc=captured.isoformat(), observed_at_utc=observed.isoformat(),
        source_set_sha256=SOURCE_HASH,
    )
    if (
        row.id <= 0 or batch.id <= 0 or batch.id != row.batch_id
        or row.source_name != SOURCE or batch.source_name != SOURCE
        or row.dataset != RAW or batch.dataset != RAW or row.row_hash != doc.packet_sha256
        or batch.source_type != "api" or batch.status != "success"
        or batch.file_path is not None or batch.error_message is not None or params != expected
        or (batch.row_count, batch.accepted_count, batch.rejected_count) != (1, 1, 0)
        or not re.fullmatch(rf"{PREFIX}_{observed:%Y%m%d%H%M%S}_[0-9a-f]{{8}}", batch.batch_no)
        or row.snapshot_date != observed.astimezone(SHANGHAI).date()
        or captured.astimezone(SHANGHAI).date() < doc.published or not batch.finished_at
        or not captured <= batch.started_at <= observed <= batch.finished_at <= datetime.now(UTC)
    ):
        raise ValueError("inconsistent grant receipt")
    verify(x, row.raw_payload)
    return Receipt(
        doc.number, row.id, batch.id, row.row_hash, doc.pdf_sha256,
        captured.isoformat(), observed.isoformat(), batch.finished_at.astimezone(UTC).isoformat(),
    )


def _read(db):
    hashes = {x.doc.packet_sha256 for x in ISSUES}
    raw, batch = RawVendorSnapshot, ImportBatch
    rows = db.scalars(select(raw).where(
        (raw.dataset == RAW) | (raw.source_name == SOURCE) | raw.row_hash.in_(hashes),
    ).limit(COUNT+1)).all()
    batches = db.scalars(select(batch).where(
        (batch.dataset == RAW) | (batch.source_name == SOURCE),
    ).limit(COUNT+1)).all()
    if not rows and not batches:
        return ()
    keyed, ids = {r.row_hash: r for r in rows}, {b.id: b for b in batches}
    if (
        len(rows) != COUNT or len(batches) != COUNT or set(keyed) != hashes
        or set(ids) != {r.batch_id for r in rows}
        or len(db.scalars(select(raw.id).where(
            raw.batch_id.in_(ids),
        ).limit(COUNT+1)).all()) != COUNT
    ):
        raise ValueError("incomplete, duplicate or changed grant set")
    receipts = []
    for x in ISSUES:
        row = keyed[x.doc.packet_sha256]
        receipts.append(_receipt(x, row, ids[row.batch_id]))
    if digest([r.sha256 for r in receipts]) != SOURCE_HASH:
        raise ValueError("changed grant collection")
    return tuple(receipts)


def _capture():
    packets = []
    for x in ISSUES:
        body = _body(x.doc.url, byte_limit=x.doc.size)
        captured = datetime.now(UTC)
        packets.append((packet(x, x.doc, body), captured))
    return tuple(packets)


def _append(db, packets):
    saved = _read(db)
    if saved:
        return saved, True
    if (
        len(packets) != COUNT or sum(len(canonical_evidence(p)) for p, _ in packets) > MAX_BYTES
        or digest([digest(p) for p, _ in packets]) != SOURCE_HASH
    ):
        raise ValueError("unexpected grant packet set")
    for x, (payload, captured) in zip(ISSUES, packets, strict=True):
        doc = x.doc
        saved = store(
            db, SOURCE, doc.url, payload["rows"], dataset=RAW, symbol=x.symbol,
            start=doc.published, end=doc.published, batch_prefix=PREFIX,
        )
        if saved["unchanged"] or saved["sha256"] != doc.packet_sha256:
            raise ValueError("unexpected grant evidence duplicate")
        batch = db.get(ImportBatch, saved["batch_id"])
        batch.request_params = dict(
            **batch.request_params, downloaded_at_utc=captured.isoformat(),
            source_set_sha256=SOURCE_HASH,
        )
        batch.finished_at = datetime.now(UTC)
    db.flush()
    db.expunge_all()
    receipts = _read(db)
    if len(receipts) != COUNT:
        raise ValueError("missing grant evidence after insert")
    return receipts, False


def _observation(x, r, control):
    doc = x.doc
    if (
        not isinstance(r, Receipt) or control != x.controls_sha256 or r.number != doc.number
        or r.sha256 != doc.packet_sha256 or r.pdf_sha256 != doc.pdf_sha256
        or type(r.snapshot_id) is not int or type(r.batch_id) is not int
        or r.snapshot_id <= 0 or r.batch_id <= 0
        or _utc(r.downloaded_at_utc).astimezone(SHANGHAI).date() < doc.published
        or not (_utc(r.downloaded_at_utc) <= _utc(r.observed_at_utc)
                <= _utc(r.finished_at_utc) <= datetime.now(UTC))
    ):
        raise ValueError("unbound Shenzhen grant evidence")
    attrs = dict(
        receipt=asdict(r), controls_sha256=control, evidence_sha256=SOURCE_HASH,
        record=str(x.record), ex=str(x.ex), listed=str(x.ex), payment=str(x.ex),
        cash_per_share=str(x.cash), base=x.base, unrestricted=x.unrestricted,
        kind="capital_reserve", fraction_rule="largest_remainder_random_ties",
        individual_credit_verified=False, research_only=True, pit_verified=False,
    )
    return MARKET, doc.published, doc.number, x.symbol, x.ratio, attrs, SOURCE


def _grant(observation):
    dataset, stamp, num, symbol, value, attrs, source = observation
    ex = date.fromisoformat(attrs["ex"])
    signature = digest([dataset, str(stamp), num, symbol, format(value, ".10f"), attrs, source])
    return Grant(
        symbol, stamp, date.fromisoformat(attrs["record"]), ex,
        date.fromisoformat(attrs["payment"]), date.fromisoformat(attrs["listed"]),
        D(attrs["cash_per_share"]), value.quantize(D(".0000001")), attrs["base"],
        attrs["unrestricted"], ACTIONS[symbol, ex], Receipt(**attrs["receipt"]),
        attrs["controls_sha256"], signature,
    )


def _market(receipts, controls):
    if (
        len(receipts) != COUNT or len({r.batch_id for r in receipts}) != COUNT
        or len({r.snapshot_id for r in receipts}) != COUNT or set(controls) != set(ACTIONS)
    ):
        raise ValueError("unverified grant projection inputs")
    expected = [
        _observation(x, r, controls[x.key]) for x, r in zip(ISSUES, receipts, strict=True)
    ]
    with _memory(Snapshot) as db:
        for dataset, d, key, symbol, value, attrs, source in expected:
            db.add(Snapshot(
                dataset=dataset, snapshot_date=d, item_key=key, symbol=symbol, value=value,
                attributes=attrs, source_name=source,
            ))
        db.flush()
        db.expunge_all()
        actual = [
            (dataset, d, key, symbol, D(amount), attrs, source)
            for dataset, d, key, symbol, amount, attrs, source in db.execute(select(
                Snapshot.dataset, Snapshot.snapshot_date, Snapshot.item_key, Snapshot.symbol,
                cast(Snapshot.value, String), Snapshot.attributes, Snapshot.source_name,
            ).order_by(Snapshot.snapshot_date))
        ]
    if actual != expected:
        raise ValueError("grant changed within isolated market")
    return {x.key: _grant(row) for x, row in zip(ISSUES, actual, strict=True)}


def validate(proof):
    """Check the frozen projection only. Use load_grants() to recheck current storage."""
    if not isinstance(proof, Grant):
        raise ValueError("expected a verified Shenzhen grant")
    x = next((x for x in ISSUES if x.key == (proof.symbol, proof.ex_date)), None)
    if (
        x is None or proof.research_only is not True or proof.pit_verified is not False
        or type(proof.base) is not int or type(proof.unrestricted) is not int
        or not isinstance(proof.cash_per_share, D)
        or not isinstance(proof.transfer_ratio, D)
        or proof != _grant(_observation(x, proof.receipt, proof.controls_sha256))
    ):
        raise ValueError("changed Shenzhen grant observation")


def load_grants() -> dict[tuple[str, date], Grant]:
    """Read-only. No fallback downloads and no persistence of research observations."""
    with _control() as db:
        controls, receipts = _controls(db), _read(db)
    if not receipts:
        raise ValueError("missing verified Shenzhen grants")
    return _market(receipts, controls)


def _report(status, observations):
    return dict(status=status, documents=COUNT, evidence_sha256=SOURCE_HASH,
                events=[asdict(observations[x.key]) for x in ISSUES])


def collect(*, persist=False):
    if type(persist) is not bool:
        raise ValueError("explicit grant storage mode required")
    if persist:
        with _control() as db:
            controls, previous = _controls(db), _read(db)
        if previous:
            return _report("reused", _market(previous, controls))
    packets = _capture()
    with _memory(ImportBatch, RawVendorSnapshot) as db:
        _append(db, packets)
    if not persist:
        return dict(
            status="dry_run", documents=COUNT, evidence_sha256=SOURCE_HASH,
            pdf_bytes=sum(x.doc.size for x in ISSUES),
            canonical_bytes=sum(len(canonical_evidence(p)) for p, _ in packets),
            market_verified=False,
        )
    with duckdb_write_lock(timeout_seconds=10):
        with _control(write=True) as db:
            controls = _controls(db)
            saved, reused = _append(db, packets)
            expected = _market(saved, controls)
        actual = load_grants()
        if actual != expected:
            raise ValueError("grant receipts changed after commit")
    return _report("reused" if reused else "stored", actual)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--store", action="store_true", help="append two approved raw PDFs")
    print(json.dumps(collect(persist=parser.parse_args(argv).store), default=str, sort_keys=True))


if __name__ == "__main__":
    main()
