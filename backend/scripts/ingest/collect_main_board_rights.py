"""Verify six issuer PDFs. Only --store can append the complete set to main raw."""

import argparse
import json
from collections.abc import Callable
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
from app.repositories.raw import RawDailyBarImportRepository
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI
from scripts.ingest.advance_510300_research_market import _body
from scripts.ingest.collect_002013_exchange import Receipt, _control, _memory, _utc, digest
from scripts.ingest.collect_510300_research_evidence import canonical_evidence
from scripts.ingest.main_board_rights_contract import (
    ACTIONS as ACTIONS,
    ISSUES,
    SOURCE_HASH,
    Issue,
    Notice,
    packet,
    verify,
)

RAW = "stock_main_board_rights_evidence_v1"
MARKET = "stock_main_board_rights_observation_v1"
SOURCE = "cninfo_main_board_rights"
COUNT = 6
MAX_BYTES = 8_450_000


@dataclass(frozen=True, slots=True)
class Rights:
    symbol: str
    disclosed: date
    record_date: date
    payment_start: date
    payment_end: date
    clearing_date: date
    ex_date: date
    suspended_days: tuple[date, ...]
    ratio: D
    price: D
    action: tuple
    receipts: tuple[Receipt, Receipt]
    controls_sha256: str
    sha256: str
    research_only: bool = True
    pit_verified: bool = False


@dataclass(frozen=True, slots=True)
class Archive:
    """A fixed set of three issue pairs. Each entry point owns exactly one set."""

    issues: tuple[Issue, ...]
    source_hash: str
    raw: str
    market: str
    source: str
    prefix: str
    max_bytes: int
    verify: Callable[[Issue, Notice, dict], None]

    def __post_init__(self):
        docs = [d for issue in self.issues for d in (issue.offer, issue.result)]
        if (
            len(docs) != COUNT or len({d.number for d in docs}) != COUNT
            or len({d.packet_sha256 for d in docs}) != COUNT
            or len({i.key for i in self.issues}) != len(self.issues)
            or digest([d.packet_sha256 for d in docs]) != self.source_hash
            or not 0 < self.max_bytes <= MAX_BYTES
        ):
            raise ValueError("invalid rights archive contract")


def _original():
    return Archive(ISSUES, SOURCE_HASH, RAW, MARKET, SOURCE, "rights", MAX_BYTES, verify)


def _documents(archive=None):
    return tuple((x, n) for x in (archive or _original()).issues for n in (x.offer, x.result))


def _control_hash(issue):
    return digest([[list(map(str, row)) for row in block] for block in (
        [issue.identity], issue.calendar, issue.statuses, [issue.action],
    )])


def _controls(db, archive):
    controls = {}
    for issue in archive.issues:
        symbol, end = issue.key
        identity = db.execute(select(
            Security.symbol, Security.raw_symbol, Security.exchange, Security.currency,
            Security.security_type, Security.list_date, Security.delist_date, Security.source_name,
        ).where(Security.symbol == symbol)).one_or_none()
        t = TradingCalendar
        calendar = tuple(db.execute(select(
            t.exchange, t.trade_date, t.is_open, t.source_name,
        ).where(
            t.exchange.in_(("SH", "SZ")), t.is_open.is_(True),
            t.trade_date.between(issue.record, end) | (t.trade_date == issue.offer.published),
        ).order_by(t.exchange, t.trade_date)))
        s = SecurityStatusEvent
        statuses = tuple(db.execute(select(
            s.symbol, s.trade_date, s.status, s.source_name, s.source_type, s.batch_id,
        ).where(
            s.symbol == symbol, s.trade_date.between(issue.record, end),
        ).order_by(s.trade_date).limit(9)))
        a = CorporateAction
        fields = (a.cash_dividend, a.bonus_share_ratio, a.transfer_share_ratio,
                  a.rights_issue_ratio, a.rights_issue_price, a.split_ratio)
        rows = db.execute(select(
            a.id, a.symbol, a.ex_date, a.action_type, *(cast(f, String) for f in fields),
            a.source_name, a.record_date, a.payment_date, a.source_event_id,
        ).where(a.symbol == symbol, a.ex_date.between(issue.record, end)).limit(2))
        actions = tuple(
            (*r[:4], *(D(v) if v is not None else None for v in r[4:10]), *r[10:]) for r in rows
        )
        if (
            identity != issue.identity or calendar != issue.calendar
            or statuses != issue.statuses or actions != (issue.action,)
        ):
            raise ValueError(f"changed identity, sessions, trading status or rights for {symbol}")
        controls[issue.key] = _control_hash(issue)
    return controls


def _params(issue, notice, captured, observed, archive):
    return dict(
        symbol=issue.symbol, scope="raw_only", endpoint=notice.url,
        downloaded_at_utc=captured.isoformat(), observed_at_utc=observed.isoformat(),
        response_sha256=notice.packet_sha256, source_set_sha256=archive.source_hash,
    )


def _batch_no(notice, params, archive):
    return f"{archive.prefix}_{notice.number}_{digest(params)[:32]}"


def _receipt(issue, notice, row, batch, archive):
    params = batch.request_params
    if not isinstance(params, dict):
        raise ValueError("invalid rights request metadata")
    captured = _utc(params.get("downloaded_at_utc"))
    observed = _utc(params.get("observed_at_utc"))
    if (
        row.id <= 0 or batch.id <= 0 or row.batch_id != batch.id
        or row.dataset != archive.raw or batch.dataset != archive.raw
        or row.source_name != archive.source or batch.source_name != archive.source
        or batch.source_type != "api" or batch.status != "success"
        or batch.file_path is not None or batch.error_message is not None
        or (batch.row_count, batch.accepted_count, batch.rejected_count) != (1, 1, 0)
        or params != _params(issue, notice, captured, observed, archive)
        or batch.batch_no != _batch_no(notice, params, archive)
        or not batch.finished_at or captured.astimezone(SHANGHAI).date() < notice.published
        or not captured <= batch.started_at <= observed <= batch.finished_at <= datetime.now(UTC)
        or row.snapshot_date != observed.astimezone(SHANGHAI).date()
        or row.row_hash != notice.packet_sha256
    ):
        raise ValueError("inconsistent rights receipt")
    archive.verify(issue, notice, row.raw_payload)
    return Receipt(
        notice.number, row.id, batch.id, row.row_hash, notice.pdf_sha256, captured.isoformat(),
        observed.isoformat(), batch.finished_at.astimezone(UTC).isoformat(),
    )


def _read(db, archive):
    raw, batch = RawVendorSnapshot, ImportBatch
    hashes = {n.packet_sha256 for _, n in _documents(archive)}
    rows = db.scalars(select(raw).where(
        (raw.dataset == archive.raw) | (raw.source_name == archive.source)
        | raw.row_hash.in_(hashes),
    ).limit(COUNT+1)).all()
    batches = db.scalars(select(batch).where(
        (batch.dataset == archive.raw) | (batch.source_name == archive.source),
    ).limit(COUNT+1)).all()
    if not rows and not batches:
        return ()
    ids = {b.id: b for b in batches}
    by_hash = {row.row_hash: row for row in rows}
    if (
        len(rows) != COUNT or len(batches) != COUNT or set(ids) != {r.batch_id for r in rows}
        or set(by_hash) != hashes
        or len(db.scalars(select(RawVendorSnapshot.id).where(
            RawVendorSnapshot.batch_id.in_(ids),
        ).limit(COUNT+1)).all()) != COUNT
    ):
        raise ValueError("partial, duplicated or changed rights set")
    receipts = []
    for issue, notice in _documents(archive):
        row = by_hash[notice.packet_sha256]
        receipts.append(_receipt(issue, notice, row, ids[row.batch_id], archive))
    if digest([r.sha256 for r in receipts]) != archive.source_hash:
        raise ValueError("changed rights evidence set")
    return tuple(receipts)


def _capture(archive=None):
    packets = []
    for issue, notice in _documents(archive):
        body = _body(notice.url, byte_limit=notice.size)
        captured = datetime.now(UTC)
        packets.append((packet(issue, notice, body), captured))
    return tuple(packets)


def _append(db, packets, archive=None):
    """Require a dedicated transaction and either zero or all six verified receipts."""
    archive = archive or _original()
    previous = _read(db, archive)
    if previous:
        return previous, True
    if (
        len(packets) != COUNT
        or sum(len(canonical_evidence(p)) for p, _ in packets) > archive.max_bytes
        or digest([digest(p) for p, _ in packets]) != archive.source_hash
    ):
        raise ValueError("unreviewed rights source set")
    repo = RawDailyBarImportRepository()
    for (issue, notice), (data, captured) in zip(_documents(archive), packets, strict=True):
        observed = datetime.now(UTC)
        params = _params(issue, notice, captured, observed, archive)
        batch = repo.create_batch(
            db, batch_no=_batch_no(notice, params, archive), source_name=archive.source,
            source_type="api", dataset=archive.raw, request_params=params,
        )
        db.add(RawVendorSnapshot(
            batch_id=batch.id, source_name=archive.source, dataset=archive.raw,
            snapshot_date=observed.astimezone(SHANGHAI).date(),
            raw_payload=data, row_hash=notice.packet_sha256,
        ))
        repo.finish_batch(
            db, batch, status="success", row_count=1, accepted_count=1, rejected_count=0,
        )
        batch.finished_at = datetime.now(UTC)
    db.flush()
    db.expunge_all()
    saved = _read(db, archive)
    if len(saved) != COUNT:
        raise ValueError("unverified rights insert")
    return saved, False


def _rows(issue, receipts, control, archive=None):
    archive = archive or _original()
    if (
        issue not in archive.issues
        or len(receipts) != 2 or control != _control_hash(issue)
        or len({r.batch_id for r in receipts}) != 2 or len({r.snapshot_id for r in receipts}) != 2
    ):
        raise ValueError("unbound market controls or receipts")
    offer, result = issue.offer, issue.result
    rows = []
    for doc, receipt in zip((offer, result), receipts, strict=True):
        if (
            not isinstance(receipt, Receipt) or receipt.number != doc.number
            or receipt.pdf_sha256 != doc.pdf_sha256 or receipt.sha256 != doc.packet_sha256
            or type(receipt.batch_id) is not int or type(receipt.snapshot_id) is not int
            or receipt.batch_id <= 0 or receipt.snapshot_id <= 0
            or _utc(receipt.downloaded_at_utc).astimezone(SHANGHAI).date() < doc.published
            or not (_utc(receipt.downloaded_at_utc) <= _utc(receipt.observed_at_utc)
                    <= _utc(receipt.finished_at_utc) <= datetime.now(UTC))
        ):
            raise ValueError("unbound rights evidence")
        attrs = dict(
            receipt=asdict(receipt), controls_sha256=control, research_only=True,
            pit_verified=False, record_date=str(issue.record), price=str(issue.price),
            ratio=str(issue.ratio), base=issue.base, offered=issue.offered,
        )
        if doc == offer:
            attrs.update(
                kind="offer", unpaid_lapses=True, scheduled_ex_date=str(result.published),
                suspended_days=list(map(str, issue.suspended)),
            )
        else:
            attrs.update(kind="result", resumed=True, subscribed=issue.subscribed)
        rows.append((
            archive.market, doc.published, doc.number, issue.symbol, issue.price, attrs,
            archive.source,
        ))
    return rows


def _proof(rows, archive=None):
    first, second = rows
    offer, result = first[5], second[5]
    stops = tuple(date.fromisoformat(v) for v in offer["suspended_days"])
    symbol, ex = first[3], second[1]
    archive = archive or _original()
    actions = {i.key: i.action for i in archive.issues}
    signature = digest([
        [dataset, str(d), key, s, format(value, ".10f"), attrs, source]
        for dataset, d, key, s, value, attrs, source in rows
    ])
    return Rights(
        symbol, first[1], date.fromisoformat(offer["record_date"]),
        stops[0], stops[4], stops[5], ex, stops, D(offer["ratio"]), D(offer["price"]),
        actions[symbol, ex], (Receipt(**offer["receipt"]), Receipt(**result["receipt"])),
        offer["controls_sha256"], signature,
    )


def _market(receipts, controls, archive=None):
    """Keep offer and result at distinct publication dates. No permanent market writes."""
    archive = archive or _original()
    if (
        len(receipts) != COUNT or set(controls) != {i.key for i in archive.issues}
        or len({r.batch_id for r in receipts}) != COUNT
        or len({r.snapshot_id for r in receipts}) != COUNT
    ):
        raise ValueError("incomplete rights projection")
    expected = []
    for i, issue in enumerate(archive.issues):
        expected.extend(_rows(issue, receipts[2*i:2*i+2], controls[issue.key], archive))
    with _memory(Snapshot) as db:
        for dataset, d, key, symbol, value, attrs, source in expected:
            db.add(Snapshot(
                dataset=dataset, snapshot_date=d, item_key=key, symbol=symbol,
                value=value, attributes=attrs, source_name=source,
            ))
        db.flush()
        db.expunge_all()
        actual = [
            (dataset, d, key, symbol, D(amount), attrs, source)
            for dataset, d, key, symbol, amount, attrs, source in db.execute(select(
                Snapshot.dataset, Snapshot.snapshot_date, Snapshot.item_key, Snapshot.symbol,
                cast(Snapshot.value, String), Snapshot.attributes, Snapshot.source_name,
            ).order_by(Snapshot.id))
        ]
    if actual != expected:
        raise ValueError("changed market projection")
    return {
        issue.key: _proof(actual[2*i:2*i+2], archive)
        for i, issue in enumerate(archive.issues)
    }


def validate(proof):
    """Verify an offline observation's internal consistency, not database freshness."""
    _validate(proof, _original())


def _validate(proof, archive):
    if not isinstance(proof, Rights):
        raise ValueError("expected a rights observation")
    issue = next((x for x in archive.issues if x.key == (proof.symbol, proof.ex_date)), None)
    if (
        issue is None or proof.research_only is not True or proof.pit_verified is not False
        or not isinstance(proof.price, D) or not isinstance(proof.ratio, D)
        or proof != _proof(_rows(issue, proof.receipts, proof.controls_sha256, archive), archive)
    ):
        raise ValueError("changed rights observation")


def load_rights() -> dict[tuple[str, date], Rights]:
    """Read existing receipts only. No network requests, signals or missing-data fallback."""
    return _load(_original())


def _load(archive):
    with _control() as db:
        controls, receipts = _controls(db, archive), _read(db, archive)
    if not receipts:
        raise ValueError("missing verified rights receipts")
    return _market(receipts, controls, archive)


def _report(status, observations, archive=None):
    archive = archive or _original()
    return dict(
        status=status, documents=COUNT, evidence_sha256=archive.source_hash,
        events=[asdict(observations[issue.key]) for issue in archive.issues],
    )


def collect(*, persist=False):
    return _collect(_original(), persist=persist, capture=_capture, load=load_rights)


def _collect(archive, *, persist, capture, load):
    if type(persist) is not bool:
        raise ValueError("explicit storage mode required")
    if persist:
        with _control() as db:
            controls, existing = _controls(db, archive), _read(db, archive)
        if existing:
            return _report("reused", _market(existing, controls, archive), archive)
    packets = capture()
    with _memory(ImportBatch, RawVendorSnapshot) as db:
        _append(db, packets, archive)
    if not persist:
        return dict(
            status="dry_run", documents=COUNT, evidence_sha256=archive.source_hash,
            pdf_bytes=sum(n.size for _, n in _documents(archive)),
            canonical_bytes=sum(len(canonical_evidence(p)) for p, _ in packets),
            market_verified=False,
        )
    with duckdb_write_lock(timeout_seconds=10):
        with _control(write=True) as db:
            controls = _controls(db, archive)
            saved, reused = _append(db, packets, archive)
            # Validate the read-back through the isolated market before commit.
            expected = _market(saved, controls, archive)
        observations = load()
        if observations != expected:
            raise ValueError("rights evidence changed after commit")
    return _report("reused" if reused else "stored", observations, archive)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--store", action="store_true", help="append six verified raw PDFs")
    print(json.dumps(collect(persist=parser.parse_args(argv).store), default=str, sort_keys=True))


if __name__ == "__main__":
    main()
