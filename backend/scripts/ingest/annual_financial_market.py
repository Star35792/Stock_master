"""Reconcile annual statements into read-only, ex-post observations.

The issuer and provider clocks are a retrospective proxy. The separate receipt
clock is generally MUCH later. No observation is certified as historically known.
The consumer must check issuer industry and share comparability independently.
"""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D, Inexact, localcontext
from hashlib import sha256
from itertools import batched, groupby, islice
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from app.data_sources import eastmoney_annual as em, hithink_statement_batch as hi
from app.market.stock_board import StockBoard, stock_board
from app.repositories.fundamental.revision import statement_content_hash
from scripts.ingest import collect_annual_evidence as archive

VERSION = "annual_two_source_observations_v1"
YEARS, SH = archive.YEARS, archive.store.SH
START, END = date(2021, 1, 18), date(2026, 12, 25)
CENT, EPS_UNIT = D(".01"), D(".0001")
HI, EM = archive.store.SOURCES
METRICS = {
    "income": (
        "parent_holder_net_profit", "net_profit", "basic_eps", "profit_total", "income_tax_expense",
    ),
    "cash_flow": (
        "act_cash_flow_net", "invest_cash_flow_net", "financing_cash_flow_net",
        "cash_equivalents_net_addition",
    ),
    "balance": ("assets_total", "total_debt", "holder_equity_total"),
}


class Reference(NamedTuple):
    source: str
    kind: str
    batch_id: int
    sha256: str
    observed_at: datetime
    revision: int | None = None


class Annual(NamedTuple):
    symbol: str
    year: int
    source_day: date
    observed_at: datetime
    parent_holder_net_profit: D
    net_profit: D
    basic_eps: D
    act_cash_flow_net: D
    assets_total: D
    total_debt: D
    holder_equity_total: D
    org_code: str
    parent_delta: D
    eps_delta: D
    balance_delta: D
    income_delta: D
    cash_unexplained: D
    report_days: tuple[date, ...]
    eastmoney_days: tuple[date, ...]
    refs: tuple[Reference, ...]


class _Part(NamedTuple):
    ref: Reference
    days: tuple[date, ...]
    values: tuple[D | None, ...]
    org: str | None = None
    superseded: date | None = None


class _Slot(NamedTuple):
    first: date | None
    first_local: date | None
    observed: date | None
    status: str
    annual: Annual | None
    superseded: date | None = None


@dataclass(frozen=True, slots=True)
class AnnualMarket:
    _lives: MappingProxyType
    _years: MappingProxyType
    _summary: str

    @property
    def proof(self):
        return json.loads(self._summary)

    def _window(self, symbol, day, *, historical):
        if type(day) is not date or not START <= day <= END:
            raise ValueError("outside the reviewed annual observation period")
        if symbol not in self._lives:
            return "outside_universe"
        start, end = self._lives[symbol]
        if day < start or end is not None and day >= end:
            return "outside_listing"
        if day < date(2021, 4, 6) and symbol.endswith(".SZ") and symbol[:6] >= "002001":
            return "before_board_merger"

        # Never search backward for three convenient years. An earlier disclosure
        # advances the required year even when the other source has yet to agree.
        latest = day.year - 1
        next_up = self._years[symbol, latest]
        first = next_up.first if historical else next_up.first_local
        if day.month <= 4 and (first is None or day <= first):
            latest -= 1
        out = []
        for year in (latest, latest-1, latest-2):
            slot = self._years[symbol, year]
            if not historical and (slot.observed is None or day <= slot.observed):
                return "not_observed"
            row = slot.annual
            if row is None:
                return slot.status
            if day <= row.source_day:
                return "pending_disclosure"
            if slot.superseded is not None and day > slot.superseded:
                return "revised"
            if out and row.org_code != out[0].org_code:
                return "issuer_changed"
            out.append(row)
        return tuple(reversed(out))

    def observe(self, symbol: str, day: date) -> tuple[Annual, Annual, Annual] | None:
        """Require local receipts AND disclosures before the day. Oldest year first."""
        result = self._window(symbol, day, historical=False)
        return None if isinstance(result, str) else result

    def historical(self, symbol: str, day: date) -> tuple[Annual, Annual, Annual] | None:
        """Ex-post disclosure coverage only. Never pass this data to a replay."""
        result = self._window(symbol, day, historical=True)
        return None if isinstance(result, str) else result

    def reason(self, symbol: str, day: date, *, historical=False) -> str:
        """Post-hoc audit diagnostics. A missing observation never means zero earnings."""
        result = self._window(symbol, day, historical=historical)
        return result if isinstance(result, str) else "ok"


def _receipt(request, done, batches):
    item = done.pop(request.key, None)
    if item is None:
        return None
    batch, cap = item
    if (
        type(batch) is not int or batch <= 0 or batch in batches
        or cap.request != request or cap.error or cap.observed.tzinfo is None
    ):
        raise ValueError("invalid annual capture identity")
    batches.add(batch)
    return cap, Reference(
        request.source, request.kind, batch, sha256(cap.raw.encode()).hexdigest(),
        cap.observed.astimezone(UTC),
    )


def _summaries(names, done, batches):
    result = {}
    allowed = set(names)
    for year in YEARS:
        raw, refs, page, pages = [], [], 1, 1
        while page <= pages:
            item = _receipt(archive.summary(year, page), done, batches)
            if not item:
                if page == 1:
                    break
                raise ValueError("missing annual summary page")
            cap, ref = item
            n, _, rows = em.parse(cap.raw, year, page)
            if n > archive.store.MAX_GROUP or (page != 1 and pages != n) or cap.count != len(rows):
                raise ValueError("changed annual summary pagination")
            pages = n
            raw.append(cap.raw)
            refs.append(ref)
            page += 1
        if not raw:
            continue
        for i, row in enumerate(em.parse_year(raw, year)):
            symbol = row["SECUCODE"]
            if symbol in allowed:
                result[symbol, year] = _Part(
                    refs[i // em.PAGE_SIZE],
                    tuple(datetime.fromisoformat(row[k]).date()
                          for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME")),
                    (row["PARENT_NETPROFIT"], row["BASIC_EPS"]), row["ORG_CODE"],
                )
    return result


def _early(names, done, batches):
    """Decode only the historical batches missing from the revision store."""
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for codes in batched(names, 10, strict=False):
        for kind in hi.PATHS:
            item = _receipt(archive.statement(kind, codes), done, batches)
            if not item:
                continue
            cap, ref = item
            rows = hi.parse(cap.raw, kind, codes, archive.START, archive.END)
            if cap.count != sum(map(len, rows.values())):
                raise ValueError("changed historical financial statement count")
            for symbol, records in rows.items():
                for row in records:
                    report = epoch + timedelta(milliseconds=row["report_date_ms"])
                    yield (symbol, row["fiscal_year"], kind), _Part(
                        ref, (report.astimezone(SH).date(),),
                        tuple(row.get(k) for k in METRICS[kind]),
                    )


def _recent(db, names):
    """First local annual versions only, never the current mutable statement view."""
    allowed = set(names)
    # Keep each no-spill sort to a single year of potentially wide JSON rows.
    for year in range(archive.END + 1, YEARS[-1] + 1):
        yield from _recent_year(db, allowed, year)


def _recent_year(db, allowed, fiscal_year):
    cursor = db.execute("""
        SELECT symbol, fiscal_year, statement_type, revision_no, period_end, report_date,
               source_name, batch_id, currency, created_at, updated_at, row_hash, metrics
        FROM fundamental.financial_statement_revision
        WHERE period='annual' AND fiscal_period='FY' AND fiscal_year = ?
          AND statement_type IN ('income','cash_flow','balance')
        ORDER BY symbol, fiscal_year, statement_type, revision_no
    """, [fiscal_year])
    rows = (r for chunk in iter(lambda: cursor.fetchmany(128), []) for r in chunk)
    for key, group in groupby(rows, key=lambda row: row[:3]):
        symbol, year, kind = key
        if symbol not in allowed:
            continue
        versions = list(islice(group, 2))
        rev, end, reported, source, batch, ccy, seen, changed, digest, raw = versions[0][3:]
        if (
            rev != 1 or end != date(year, 12, 31) or not reported or source != HI
            or not batch or batch < 1 or ccy != "CNY" or not seen or not seen.tzinfo
            or changed != seen or not raw or not digest
        ):
            continue
        if statement_content_hash(dict(
            period_end=end, report_date=reported, currency=ccy, metrics=json.loads(raw),
        )) != digest:
            raise ValueError("annual revision content hash mismatch")
        metrics = json.loads(raw, parse_int=D, parse_float=D)
        if not isinstance(metrics, dict):
            raise ValueError("non-object annual metrics")
        # A later correction must not erase a previous valid observation, or
        # stand in for the version reviewed against the second source.
        corrected = None
        if len(versions) > 1:
            newer = versions[1]
            if newer[3] != 2 or not newer[9] or newer[9] < seen:
                raise ValueError("ambiguous annual revision chain")
            corrected = newer[9].astimezone(SH).date()
        yield key, _Part(
            Reference(HI, kind, batch, digest, seen.astimezone(UTC), rev),
            (reported,), tuple(metrics.get(k) for k in METRICS[kind]),
            superseded=corrected,
        )


def _catalog(db, names):
    rows = db.execute("""
        SELECT symbol,list_date,delist_date FROM market.security
        WHERE security_type='stock' AND list_date<=? AND (delist_date IS NULL OR delist_date>=?)
        ORDER BY symbol
    """, [END, START]).fetchall()
    lives = {s: (start, end) for s, start, end in rows
             if stock_board(s) in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)}
    if (tuple(lives) != names or len(rows) != len({s for s, *_ in rows})
            or any(end and end <= start for start, end in lives.values())):
        raise ValueError("changed annual financial universe")
    return lives


def _match(left, right, unit):
    return (
        (left > 0) == (right > 0) and (left < 0) == (right < 0)
        and abs(left - right) <= unit
    )


def _reconcile(symbol, year, life, reports, summary):
    """Invalid observations carry a reason only. Keep signed differences in audit evidence."""
    end = date(year, 12, 31)
    parts = tuple(reports.get((symbol, year, k)) for k in METRICS) + (summary,)
    clocks = [(d, p.ref.observed_at.astimezone(SH).date()) for p in parts if p
              for d in p.days if d > end]
    first = min((d for d, _ in clocks), default=None)
    local = min((max(d, obs) for d, obs in clocks), default=None)
    observed = max((obs for _, obs in clocks), default=None)

    def reject(reason, delta=()):
        return _Slot(first, local, observed, reason, None), delta

    if life[0] > end or life[1] is not None and life[1] <= end:
        return reject("outside_listing")
    if not summary:
        return reject("missing_summary")
    if not all(parts):
        return reject("missing_statement")
    if any(not end < min(p.days) <= max(p.days) <= p.ref.observed_at.astimezone(SH).date()
           for p in parts):
        return reject("inconsistent_dates")
    if any(v is None for v in parts[0].values[3:]):
        return reject("missing_profit_or_tax")
    if any(v is None for v in parts[1].values):
        return reject("missing_cash_flow")
    values = tuple(v for part in parts for v in part.values)
    if not all(isinstance(v, D) and v.is_finite() and v.adjusted() < 26
               and v.as_tuple().exponent >= -18 for v in values):
        return reject("missing_or_invalid_metrics")
    (parent, profit, eps, pre_tax, tax, cash, invest, financing, change,
     assets, debt, equity, em_parent, em_eps) = values
    with localcontext(prec=52) as ctx:
        ctx.traps[Inexact] = True
        # The provider does not break out the FX effect. Report the residual
        # separately rather than declaring a cash-flow identity it cannot prove.
        delta = (parent-em_parent, eps-em_eps, assets-debt-equity, pre_tax-tax-profit,
                 change-cash-invest-financing)
        if assets <= 0 or debt < 0 or abs(delta[2]) > CENT:
            return reject("unbalanced", delta)
        if abs(delta[3]) > CENT:
            return reject("income_unbalanced", delta)
        if not _match(parent, em_parent, CENT):
            return reject("parent_mismatch", delta)
        if not _match(eps, em_eps, EPS_UNIT):
            return reject("eps_mismatch", delta)
    reported = tuple(p.days[0] for p in parts[:-1])
    refs = tuple(p.ref for p in parts)
    row = Annual(
        symbol, year, max(*reported, *summary.days), max(r.observed_at for r in refs),
        parent, profit, eps, cash, assets, debt, equity, summary.org, *delta,
        reported, summary.days, refs,
    )
    superseded = min((p.superseded for p in parts if p.superseded), default=None)
    return _Slot(first, local, observed, "ok", row, superseded), delta


def _build(names, done, db):
    lives = _catalog(db, names)
    raw_counts = Counter(cap.request.kind for _, cap in done.values())
    receipts = archive.store.digest(sorted(
        (key, batch, cap.observed.astimezone(UTC), cap.count, sha256(cap.raw.encode()).hexdigest())
        for key, (batch, cap) in done.items()
    ))
    batches = set()
    summaries = _summaries(names, done, batches)
    reports = dict(_early(names, done, batches))
    early_rows = len(reports)
    if done:
        raise ValueError("unrecognized annual capture in frozen request set")
    reports.update(_recent(db, names))
    slots, counts, discrepancies = {}, defaultdict(Counter), Counter()
    digest, audit = sha256(), sha256()
    stats, missing = Counter(), defaultdict(Counter)
    examples = {}
    observed = []
    for s in names:
        for year in YEARS:
            key = s, year
            slot, delta = _reconcile(s, year, lives[s], reports, summaries.get(key))
            slots[key] = slot
            counts[year][slot.status] += 1
            if slot.status != "outside_listing":
                for kind in METRICS:
                    missing[year][kind] += (s, year, kind) not in reports
                missing[year]["summary"] += key not in summaries
            if delta:
                for k, diff in zip(
                    ("parent", "eps", "balance", "income", "cash_unexplained"), delta, strict=True,
                ):
                    discrepancies[k] += bool(diff)
            refs = tuple(p.ref for p in (
                *(reports.get((s, year, k)) for k in METRICS), summaries.get(key),
            ) if p)
            audit.update(archive.store.digest((key, slot.status, slot.superseded, delta, refs))
                         .encode())
            if delta and slot.status != "ok" and slot.status not in examples:
                examples[slot.status] = dict(
                    symbol=s, year=year, deltas=[str(v) for v in delta],
                    batch_ids=[ref.batch_id for ref in refs],
                )
            if slot.annual:
                row = slot.annual
                observed.append(row.observed_at)
                stats["different_announcement_days"] += len(
                    {*row.report_days, row.eastmoney_days[0]},
                ) > 1
                stats["cash_unexplained_over_cent"] += abs(row.cash_unexplained) > CENT
                stats["later_revision"] += slot.superseded is not None
                digest.update(archive.store.digest(row).encode())
    market = AnnualMarket(MappingProxyType(lives), MappingProxyType(slots), "{}")
    snapshots = {}
    for day in (START, *(date(y, 6, 30) for y in range(2021, 2027)), END):
        snapshots[str(day)] = {
            label: Counter(market.reason(s, day, historical=historical) for s in names)
            for label, historical in (("observed", False), ("historical_only", True))
        }
    proof = dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False, automatic_promotion=False,
        symbols=len(names), years=tuple(YEARS), raw_batches=len(batches),
        raw_batches_by_kind=raw_counts, receipts_sha256=receipts,
        historical_statement_rows=early_rows, first_revision_rows=len(reports)-early_rows,
        missing_by_kind_while_listed=missing,
        source_counts=Counter((p.ref.kind for p in reports.values()), summary=len(summaries)),
        tolerances=dict(parent=str(CENT), eps=str(EPS_UNIT), balance=str(CENT), income=str(CENT)),
        cash_fx_reconciled=False, matched_diagnostics=stats, snapshots=snapshots,
        earliest_matched_receipt=min(observed).isoformat() if observed else None,
        latest_matched_receipt=max(observed).isoformat() if observed else None,
        discrepancy_examples=examples,
        nonzero_deltas=discrepancies, by_year=counts, matched=sum(v["ok"] for v in counts.values()),
        reconciliation_sha256=audit.hexdigest(), observations_sha256=digest.hexdigest(),
        universe_sha256=archive.store.digest(lives),
    )
    return AnnualMarket(market._lives, market._years, json.dumps(proof, sort_keys=True))


def load_market() -> AnnualMarket:
    """Read authenticated local receipts and immutable revisions. No collection or writes."""
    names, done = archive.load()
    with duckdb.connect(str(archive.store.path()), read_only=True, config={
        "threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B",
    }) as db:
        return _build(names, done, db)
