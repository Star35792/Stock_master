"""Read-only ex-post quality audit. No raw reads, model training, or trade signals.

Revision timestamps approximate the transaction start, not the commit instant.
The current ledger therefore cannot prove historical availability. No independent
publication exists here, so the public audit never assigns a composite score.
"""

import argparse
import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import NamedTuple

import duckdb

from app.config.settings import settings
from app.market.stock_board import StockBoard, stock_board
from app.repositories.fundamental.revision import statement_content_hash
from app.utils.trading_session import SHANGHAI
from scripts.research import financial_quality as quality

BOARDS = {StockBoard.SH_MAIN, StockBoard.SZ_MAIN}
CONFIG = {"threads": 1, "memory_limit": "128MB", "max_temp_directory_size": "0B"}
MAX_SYMBOLS = 64


class Revision(NamedTuple):
    """Columns of a separately curated fundamental.financial_statement_revision row."""

    symbol: str
    fiscal_year: int
    statement_type: str
    period: str
    fiscal_period: str
    revision_no: int
    period_end: date
    report_date: date
    created_at: datetime
    updated_at: datetime
    source_name: str
    batch_id: int
    currency: str
    row_hash: str
    metrics: str


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate financial metric")
    return obj


def _reject_constant(value):
    raise ValueError("non-finite statement value")


def _legacy_number(token: str) -> float:
    """The old hash uses JSON's float serialization. Only accept lossless tokens."""
    value = float(token)
    if not isfinite(value) or Decimal(json.dumps(value)) != Decimal(token):
        raise ValueError("lossy statement number")
    return value


def _head(history: list[Revision], source: str) -> tuple[dict, dict]:
    """Check the entire visible prefix. Never rescue a bad correction with an older row."""
    if not history:
        raise quality.Invalid("missing_at_cutoff")
    ordered = sorted(history, key=lambda r: r.revision_no)
    previous = None
    for version, row in enumerate(ordered, start=1):
        if (
            row.source_name != source or row.period != "annual" or row.fiscal_period != "FY"
            or row.currency != "CNY" or type(row.batch_id) is not int or row.batch_id <= 0
            or row.period_end != date(row.fiscal_year, 12, 31)
            or type(row.report_date) is not date or row.report_date <= row.period_end
            or row.updated_at != row.created_at
        ):
            raise quality.Invalid("invalid_statement_identity_or_dates")
        if row.report_date > row.created_at.astimezone(SHANGHAI).date():
            raise quality.Invalid("report_after_observation")
        if type(row.revision_no) is not int or row.revision_no != version or (
            previous and (previous.created_at >= row.created_at
                          or previous.report_date > row.report_date
                          or previous.row_hash == row.row_hash)
        ):
            raise quality.Invalid("invalid_revision_chain")
        # The original digest parsed JSON integers exactly. Check every other
        # numeric token (including nested ones) before trusting that serialization.
        try:
            metrics = json.loads(
                row.metrics, object_pairs_hook=_unique, parse_constant=_reject_constant,
                parse_float=_legacy_number,
            )
        except (TypeError, ValueError, InvalidOperation, OverflowError) as error:
            raise quality.Invalid("invalid_statement_json") from error
        if not isinstance(metrics, dict) or statement_content_hash(
            dict(period_end=row.period_end, report_date=row.report_date,
                 currency=row.currency, metrics=metrics)
        ) != row.row_hash:
            raise quality.Invalid("invalid_statement_hash")
        previous = row
    latest = ordered[-1]
    ref = dict(
        reported=latest.report_date, first_seen=ordered[0].created_at.astimezone(SHANGHAI),
        observed=latest.created_at.astimezone(SHANGHAI), revision=latest.revision_no,
        batch_id=latest.batch_id, row_hash=latest.row_hash,
    )
    return json.loads(latest.metrics, parse_float=Decimal, parse_int=Decimal), ref


def _catalog(db, symbols, checks, cutoff):
    lives, sectors = defaultdict(list), defaultdict(list)
    for symbol, listed, delisted, source, seen in db.execute("""
        SELECT symbol, list_date, delist_date, source_name, updated_at FROM market.security
        WHERE symbol IN (SELECT unnest(?)) AND security_type='stock' AND currency='CNY'
          AND exchange = split_part(symbol, '.', 2)
          AND created_at <= updated_at AND updated_at < ?
    """, [symbols, cutoff]).fetchall():
        lives[symbol].append(dict(
            list_date=listed, delist_date=delisted, source=source,
            observed=seen.astimezone(SHANGHAI),
        ))
    for symbol, label, source, start, end, seen in db.execute("""
        SELECT symbol, industry, source_name, effective_from, effective_to, updated_at
        FROM market.security_industry_history
        WHERE symbol IN (SELECT unnest(?)) AND effective_from <= ?
          AND (effective_to IS NULL OR ? < effective_to)
          AND created_at <= updated_at AND updated_at < ?
        ORDER BY symbol, effective_from, effective_to, industry, source_name
    """, [symbols, checks[-1], checks[0], cutoff]).fetchall():
        covers = [d for d in checks if start <= d and (end is None or d < end)]
        if not covers:
            continue
        sectors[symbol].append(dict(
            name=label, source=source, start=start, end=end, observed=seen.astimezone(SHANGHAI),
            covers=covers,
        ))
    return lives, sectors


def _catalog_gaps(lives, sectors, checks):
    """Require one supported industrial classification on each separate date."""
    if len(lives) != 1:
        yield dict(reason="missing_or_ambiguous_security", matches=len(lives))
    else:
        security = lives[0]
        start, end = security["list_date"], security["delist_date"]
        if not (security["source"] or "").strip():
            yield dict(reason="unverified_security_source")
        if not start or start > checks[0] or (end is not None and end <= checks[-1]):
            yield dict(reason="outside_listing")
    for day in checks:
        rows = [sector for sector in sectors if day in sector["covers"]]
        if len(rows) != 1:
            reason = "missing_or_ambiguous_industry"
        elif rows[0]["source"] != "sw_industry_history":
            reason = "unverified_industry"
        else:
            reason = quality.sector_problem(rows[0]["name"])
        if reason:
            yield dict(reason=reason, classification_date=day, matches=len(rows))


def _statements(db, symbols, day, cutoff):
    # Filter by observation only. A known correction with a bad announcement
    # date must invalidate the visible chain, not silently revive an older row.
    cursor = db.execute("""
        SELECT symbol, fiscal_year, statement_type, period, fiscal_period, revision_no,
               period_end, report_date, created_at, updated_at, source_name, batch_id,
               currency, row_hash, metrics
        FROM fundamental.financial_statement_revision
        WHERE period='annual' AND fiscal_period='FY' AND fiscal_year BETWEEN ? AND ?
          AND symbol IN (SELECT unnest(?)) AND created_at < ?
    """, [day.year - 3, day.year - 1, symbols, cutoff])
    for batch in iter(lambda: cursor.fetchmany(128), []):
        for row in batch:
            yield Revision(*row)


def _group(rows, symbols, day, cutoff):
    grouped = defaultdict(list)
    for row in rows:
        if row.symbol not in symbols or not day.year - 3 <= row.fiscal_year < day.year:
            continue
        if row.created_at.tzinfo is None:
            raise ValueError("missing statement collection timezone")
        if row.created_at < cutoff:
            grouped[row.symbol, row.fiscal_year, row.statement_type].append(row)
    return grouped


def _audit_symbol(symbol, first, sources):
    gaps, receipts, disagreements, warnings = [], [], [], []
    values = {s: {y: {} for y in range(first, first + 3)} for s in sources}
    batches = {s: set() for s in sources}
    for year in range(first, first + 3):
        disclosures = {s: {} for s in sources}
        for kind, fields in quality.requirements(year == first, revenue_history=True).items():
            seen = {}
            key = {"year": year, "statement": kind}
            for source, history in sources.items():
                identity = dict(**key, source=source)
                try:
                    if history is None:
                        raise quality.Invalid("independent_projection_unavailable")
                    metrics, receipt = _head(history[symbol, year, kind], source)
                except quality.Invalid as error:
                    gaps.append(dict(**identity, reason=str(error), fields=fields))
                    continue
                normalized, derived, issues = quality.normalize(
                    metrics, fields, peer=source == quality.SECONDARY,
                )
                if issues:
                    gaps.append(dict(**identity, reason="unusable_fields", fields=issues))
                values[source][year].update(normalized)
                batches[source].add(receipt["batch_id"])
                seen[source] = receipt["reported"]
                disclosures[source][kind] = receipt["reported"]
                receipts.append(dict(**identity, **receipt, derived=derived))
            if len(set(seen.values())) > 1:
                disagreements.append(dict(**key, reason="different_announcement_dates"))
        for source, dates in disclosures.items():
            if len(set(dates.values())) > 1:
                # Same fiscal period, separate amendment schedules. The diagnostic
                # combines latest accepted revisions, not one announcement snapshot.
                warnings.append(dict(
                    year=year, source=source, reason="different_statement_announcement_dates",
                    reported=dates,
                ))
        primary, peer = (values[s][year] for s in sources)
        for k in sorted(primary.keys() & peer.keys()):
            if primary[k] != peer[k]:
                disagreements.append(dict(year=year, field=k, reason="amount_mismatch"))
    if batches[quality.PRIMARY] & batches[quality.SECONDARY]:
        disagreements.append(dict(reason="shared_source_batch"))
    primary, peer = values[quality.PRIMARY], values[quality.SECONDARY]
    detail = None if disagreements else quality.diagnostics(primary, first)
    score = None if disagreements else quality._score(primary, peer, first)
    status = "unconfirmed"
    if disagreements:
        status = "conflict"
    elif score is not None:
        status = "score_matched"
    elif not quality.has_diagnostic(detail):
        status = "blocked"
    return dict(
        status=status,
        primary_diagnostics=detail, five_point_score=score, gaps=gaps,
        conflicts=disagreements, evidence=receipts, warnings=warnings,
    )


def audit(db, *, as_of: date, symbols: Iterable[str]) -> dict:
    """Show only ex-post diagnostics using ledger timestamps before the Shanghai date."""
    names = sorted(s.strip().upper() for s in symbols)
    if not 1 <= len(names) <= MAX_SYMBOLS or len(set(names)) != len(names) or any(
        stock_board(s) not in BOARDS for s in names
    ):
        raise ValueError(f"expected 1..{MAX_SYMBOLS} distinct SH/SZ main-board symbols")
    if type(as_of) is not date or as_of.year < 4 or as_of > datetime.now(SHANGHAI).date():
        raise ValueError("invalid financial as-of date")
    first = as_of.year - 3
    cutoff = datetime.combine(as_of, time.min, SHANGHAI)
    years = list(range(first, as_of.year))
    checks = [date(y, 12, 31) for y in years] + [as_of]
    lives, sectors = _catalog(db, names, checks, cutoff)
    sources = {
        quality.PRIMARY: _group(_statements(db, names, as_of, cutoff), names, as_of, cutoff),
        # Revision numbers share one key across vendors. Relabelling a batch
        # cannot prove a second source. Wait for a separately accepted projection.
        quality.SECONDARY: None,
    }
    results = []
    for symbol in names:
        gaps = list(_catalog_gaps(lives[symbol], sectors[symbol], checks))
        if gaps:
            row = dict(status="excluded", reason=gaps[0]["reason"], gaps=gaps,
                       primary_diagnostics=None, five_point_score=None)
        else:
            row = _audit_symbol(symbol, first, sources)
        results.append(dict(symbol=symbol, security=lives[symbol], industry=sectors[symbol], **row))
    return dict(
        version=quality.VERSION, research_only=True, diagnostic_only=True, pit_verified=False,
        as_of=as_of, cutoff_exclusive=cutoff, observation_clock="transaction_start_proxy",
        fiscal_years=years, classification_dates=checks, statement_currency="CNY",
        revision_basis="latest_accepted_per_statement", single_announcement_snapshot=False,
        value_scope="accepted_ledger_only", provider_currency_verified=False,
        provider_precision_verified=False,
        expected_sources=list(sources),
        independent_projection_visible=sources[quality.SECONDARY] is not None,
        report_date_before=as_of,
        year_end_debt_to_assets_definition=dict(
            source=quality.PRIMARY, statement="balance", ratio="total_debt/assets_total",
            ratio_unit="fraction", change_from_prior_year_pp_unit="percentage_points",
            included_in_five_point_score=False,
        ),
        annual_revenue_definition=dict(
            source=quality.PRIMARY, statement="income", field=quality.SALES,
            period="annual", observations=3, annual_intervals=2, rate_unit="fraction",
            positive_base_required=True, display_decimal_places=8,
            growth="current/prior-1", roe="net_profit/average_total_equity",
            normalized_ols_slope_per_year="ols_slope_with_intercept(t=0,1,2)/mean_revenue",
            cagr="sqrt(last/first)-1", included_in_five_point_score=False,
        ),
        current_liabilities_keys=quality.SHORT_KEYS,
        non_current_liabilities_fallback=f"total_debt-{quality.SHORT} on the same balance sheet",
        results=results,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbol", action="append", required=True)
    args = parser.parse_args()
    try:
        with duckdb.connect(settings.metadata_db_path, read_only=True, config=CONFIG) as db:
            db.execute("BEGIN TRANSACTION")
            report = audit(db, as_of=args.as_of, symbols=args.symbol)
    except duckdb.IOException as error:
        raise SystemExit("Read-only database unavailable. Retry after collection.") from error
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, default=str, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
