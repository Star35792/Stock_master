"""Transient ORM build and immutable market-only inputs for historical research."""

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import astuple, dataclass, replace
from datetime import date
from decimal import Decimal
from types import MappingProxyType

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import (
    CorporateAction,
    DailyBar,
    DailyBarSourceCompare,
    DataQualityIssue,
    ImportBatch,
    RawDailyBar,
    Security,
    SecurityStatusEvent,
    TradingCalendar,
)
from app.repositories.raw import RawDailyBarImportRepository
from app.services.daily_bar_market_builder import DailyBarMarketBuildService
from app.services.hithink_collection import _to_raw_daily_bar
from scripts.ingest import industry_etf_evidence as evidence
from scripts.ingest.advance_510300_research_market import PRICE_FIELDS
from scripts.ingest.industry_etf_contract import END, START, SYMBOLS, Event, digest
from scripts.ingest.industry_etf_review import disclosures, prices
from scripts.ingest.industry_etf_sources import SINA, SSE

VERSION = "sh_industry_etf_market_v1"
Key = tuple[str, date]


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Market:
    days: tuple[date, ...]
    listings: Mapping[str, date]
    bars: Mapping[Key, Bar]
    events: Mapping[Key, Event]
    suspended: frozenset[Key]
    sha256: str
    evidence_sha256: str
    receipts: tuple[evidence.Receipt, ...]
    research_only: bool = True
    pit_verified: bool = False


@contextmanager
def _memory():
    engine = create_engine("duckdb:///:memory:", connect_args={"config": {
        "threads": 1, "memory_limit": "1GB", "max_temp_directory_size": "0B",
        "enable_external_access": "false",
    }})
    try:
        with engine.connect() as conn:
            with conn.begin():
                for schema in ("raw", "market", "metadata"):
                    conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
                for model in (
                    ImportBatch, RawDailyBar, Security, TradingCalendar, CorporateAction,
                    SecurityStatusEvent, DailyBar, DailyBarSourceCompare, DataQualityIssue,
                ):
                    model.__table__.create(conn)
            yield conn
    finally:
        engine.dispose()


def _lineage(receipt, index):
    return {
        "snapshot_id": receipt.snapshot_id, "batch_id": receipt.batch_id,
        "raw_sha256": receipt.sha256, "row_index": index,
        "observed_at_utc": receipt.observed_at.isoformat(),
    }


def _stage(db, symbol, records, receipts):
    repo = RawDailyBarImportRepository()
    for priority, source in enumerate((SSE, SINA)):
        bars = records[source]
        receipt = receipts[source]
        batch = repo.create_batch(
            db, batch_no=f"{symbol}_{source}", source_name=source, source_type="api",
            dataset="daily_bar", request_params=_lineage(receipt, 0),
        )
        for i, record in enumerate(bars):
            raw = _to_raw_daily_bar(
                batch_id=batch.id, source_name=source, source_type="api",
                source_priority=priority, security_type="etf",
                record=replace(record, raw_payload=_lineage(receipt, i)),
            )
            raw.imported_at = receipt.observed_at
            repo.add_daily_bar(db, raw)
        repo.finish_batch(
            db, batch, status="success", row_count=len(bars), accepted_count=len(bars),
            rejected_count=0,
        )
    db.flush()
    result = DailyBarMarketBuildService().build_from_raw(
        db, symbols=[symbol], start_date=START, end_date=END,
        source_name=SSE, adjust_type="none", commit=False,
    )
    if (
        result.candidates_count != len(records[SSE]) or result.trusted_count != len(records[SSE])
        or result.rejected_count or result.issue_count or result.conflict_count
        or result.suspect_count or result.intraday_snapshot_count
    ):
        raise ValueError(f"industry ETF market rejected {symbol}: {result}")
    db.flush()


def _values(row):
    return tuple(getattr(row, f) for f in PRICE_FIELDS)


def _read_prices(db, symbol, records, receipts):
    def rows(model):
        return db.scalars(select(model).where(
            model.symbol == symbol,
        ).order_by(model.trade_date)).all()

    raw = {r.id: r for r in rows(RawDailyBar)}
    if len(raw) != 2*len(records):
        raise ValueError("incorrect ETF raw candidate count")
    verified = []
    for i, (price, pair, record) in enumerate(zip(
        rows(DailyBar), rows(DailyBarSourceCompare), records, strict=True,
    )):
        if (
            price.trade_date != record.trade_date or price.security_type != "etf"
            or price.quality_status != "trusted" or price.is_suspended or price.is_suspect
            or price.source_name != SSE or price.source_count != 2
            or price.adjust_type != "none" or _values(price) != _values(record)
            or pair.trade_date != price.trade_date or pair.is_conflict or pair.adjust_type != "none"
            or {pair.source_a, pair.source_b} != {SSE, SINA}
        ):
            raise ValueError("untrusted or changed industry ETF price")
        for source, rid in ((pair.source_a, pair.raw_id_a), (pair.source_b, pair.raw_id_b)):
            original = raw.pop(rid)
            receipt = receipts[source]
            if (
                original.trade_date != price.trade_date or original.source_name != source
                or _values(original) != _values(price) or original.security_type != "etf"
                or original.adjust_type != "none" or original.imported_at != receipt.observed_at
                or original.raw_payload != _lineage(receipt, i)
                or (source == SSE) != (price.selected_raw_id == rid)
            ):
                raise ValueError("wrong industry ETF source lineage")
        verified.append(Bar(symbol, price.trade_date, *_values(price)))
    return verified


def _actions(db, events):
    for e in events:
        db.add(CorporateAction(
            symbol=e.symbol, ex_date=e.ex_date, action_type=e.kind, record_date=e.record_date,
            payment_date=e.payment_date, cash_dividend=e.cash_per_share or None,
            split_ratio=e.split_ratio if e.kind != "cash_dividend" else None,
            source_name="sse_industry_notice", source_event_id=e.source_sha256,
            raw_payload={"announced_date": str(e.announced_date), "rounding": e.rounding,
                         "plan_sha256": e.plan_sha256},
        ))


def _event(row):
    fields = row.raw_payload
    return Event(
        row.symbol, date.fromisoformat(fields["announced_date"]), row.record_date,
        row.ex_date, row.payment_date, row.cash_dividend or Decimal(),
        row.split_ratio or Decimal(1), row.action_type, fields["rounding"],
        row.source_event_id, fields["plan_sha256"],
    )


def _references(db, days, symbol, listed, name, listing_sha, events, suspended):
    db.add(Security(
        symbol=symbol, raw_symbol=symbol[:6], exchange="SH", security_type="etf", currency="CNY",
        name=name, list_date=listed, source_name=f"sse_listing:{listing_sha[:32]}",
    ))
    _actions(db, events)
    for d in suspended:
        event, = [e for e in events if e.record_date < d < e.ex_date]
        db.add(SecurityStatusEvent(
            symbol=symbol, trade_date=d, status="suspended", source_name="sse_industry_notice",
            raw_payload={"plan_sha256": event.plan_sha256}, effective_from=d, effective_to=d,
        ))
    db.flush()
    db.expunge_all()
    master, = db.scalars(select(Security).where(Security.symbol == symbol))
    verified = [_event(e) for e in db.scalars(select(CorporateAction).where(
        CorporateAction.symbol == symbol,
    ).order_by(CorporateAction.ex_date))]
    halted = {s.trade_date for s in db.scalars(select(SecurityStatusEvent).where(
        SecurityStatusEvent.symbol == symbol, SecurityStatusEvent.status == "suspended",
    ))}
    if (
        (master.name, master.list_date, master.delist_date, master.exchange, master.currency,
         master.security_type) != (name, listed, None, "SH", "CNY", "etf")
        or listed > days[0] or verified != sorted(events, key=lambda e: e.ex_date)
        or suspended != halted
    ):
        raise ValueError("unexpected industry ETF identity or action")
    return master.list_date, verified, halted


def _strings(rows):
    return [list(map(str, astuple(row))) for row in rows]


def _build(days, packets, receipts):
    evidence.verify_packets(packets)
    if (
        len(receipts) != len(packets) or any(
            (r.symbol, r.source, r.sha256, r.observed_at) != (*p.key, p.sha256, p.observed_at)
            for r, p in zip(receipts, packets, strict=True)
        )
    ):
        raise ValueError("unmatched evidence and ETF receipts")
    listings, quotes, actions, halted = {}, {}, {}, set()
    with _memory() as conn:
        with Session(bind=conn) as db, db.begin():
            db.add_all(TradingCalendar(exchange=venue, trade_date=d, is_open=True)
                       for venue in ("SH", "SZ") for d in days)
            db.flush()
            calendar = evidence.calendar(db)
        for symbol in SYMBOLS:
            group = {p.source: p for p in packets if p.key[0] == symbol}
            refs = {r.source: r for r in receipts if r.symbol == symbol}
            with Session(bind=conn, autoflush=False) as db, db.begin():
                listings[symbol], events, suspended = _references(
                    db, calendar, symbol, *disclosures(symbol, group, calendar),
                )
                records = prices(symbol, group, calendar, suspended)
                _stage(db, symbol, records, refs)
                db.expunge_all()
                for bar in _read_prices(db, symbol, records[SSE], refs):
                    quotes[symbol, bar.trade_date] = bar
                actions.update({(symbol, e.ex_date): e for e in events})
                halted.update((symbol, d) for d in suspended)
    if len(quotes) != 19617 or len(actions) != 18 or len(halted) != 3:
        raise ValueError("different industry ETF market scope")
    market_hash = digest({
        "version": VERSION, "days": list(map(str, calendar)),
        "listings": {s: str(d) for s, d in listings.items()},
        "bars": _strings(quotes.values()), "events": _strings(actions.values()),
        "suspended": [[s, str(d)] for s, d in sorted(halted)],
    })
    return Market(
        calendar, MappingProxyType(listings), MappingProxyType(quotes), MappingProxyType(actions),
        frozenset(halted), market_hash, digest(_strings(receipts)), tuple(receipts),
    )


def load_market() -> Market:
    """Read only the frozen archive. The control connection closes before the memory build."""
    days, packets, receipts = evidence.archive()
    return _build(days, packets, receipts)
