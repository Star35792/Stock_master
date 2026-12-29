"""One-quarter disclosed A-share positions versus a specified circulating-cap basket.

All inputs are external to this pure diagnostic. The caller must independently
confirm portfolio identities, complete top-position scopes, documents, the
exchange calendar and matched prices. No NAV, carry, inferred zero holding or
subsequent disclosure enters the comparison.
"""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from hashlib import sha256

from app.market.stock_board import stock_board
from app.utils.trading_session import SESSION_CLOSE, SHANGHAI, session_settle_at

VERSION = "fund_overweight_v1"
QUARTER_ENDS = {(3, 31), (6, 30), (9, 30), (12, 31)}


@dataclass(frozen=True, slots=True)
class Portfolio:
    """One managed portfolio including all its share classes, never one row per class."""

    portfolio_id: str
    share_classes: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Comparison:
    quarter_end: date
    trade_date: date
    session_confirmed: bool
    portfolios: tuple[Portfolio, ...]
    benchmark_symbols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Holding:
    symbol: str
    market_value_cny: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class Disclosure:
    """One complete revision. Expected A-share scope and total come from the filing."""

    portfolio_id: str
    quarter_end: date
    source_name: str
    document_sha256: str
    revision: int
    published_at: datetime
    first_observed_at: datetime
    confirmed: bool
    complete_a_share_scope: bool
    currency: str
    expected_symbols: tuple[str, ...]
    expected_total_cny: Decimal
    holdings: tuple[Holding, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Valuation:
    """Same-day matched snapshot. free_shares_a counts circulating A shares in shares."""

    symbol: str
    trade_date: date
    source_name: str
    release_id: str
    currency: str
    observed_at: datetime
    close: Decimal
    free_shares_a: Decimal
    total_shares: Decimal
    float_market_cap: Decimal
    trusted_unadjusted_close: Decimal
    close_observed_at: datetime


def _text(value):
    return type(value) is str and bool(value) and value == value.strip()


def _stock(symbol):
    return _text(symbol) and symbol == symbol.upper() and stock_board(symbol) is not None


def _utc(value) -> datetime | None:
    """Order by instant, not local wall time. Reject nonexistent or unrepresentable times."""
    if type(value) is not datetime or value.tzinfo is None:
        return None
    try:
        if value.utcoffset() is None:
            return None
        instant = value.astimezone(UTC).replace(fold=0)
        back = instant.astimezone(value.tzinfo)
        if back.replace(tzinfo=None) != value.replace(tzinfo=None) or back.fold != value.fold:
            return None
        instant.astimezone(SHANGHAI)  # ensure a representable local session date
        return instant
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def _units(value, field, *, shares=False, allow_zero=False):
    if (type(value) is Decimal and value.is_finite() and value.as_tuple().exponent >= -6
            and 0 <= value < 10**24 and (allow_zero or value > 0)):
        amount = Fraction(value) * (1 if shares else 100)
        if amount.denominator == 1:
            return amount.numerator
    raise ValueError(f"invalid_{field}")


def _decimal(value: Fraction) -> Decimal:
    with localcontext(Context(prec=64, rounding=ROUND_HALF_UP)):
        return Decimal(value.numerator) / Decimal(value.denominator)


def _cny(fen: int | None) -> Decimal | None:
    return None if fen is None else _decimal(Fraction(fen, 100))


def _selection(plan, as_of):
    if type(plan) is not Comparison:
        raise ValueError("invalid_comparison_plan")
    quarter, day = plan.quarter_end, plan.trade_date
    if type(quarter) is not date or (quarter.month, quarter.day) not in QUARTER_ENDS:
        raise ValueError("invalid_quarter_end")
    if (type(day) is not date or day <= quarter or day.weekday() >= 5
            or plan.session_confirmed is not True):
        raise ValueError("invalid_comparison_session")
    audit = _utc(as_of)
    if audit is None or audit < session_settle_at(day).astimezone(UTC):
        raise ValueError("unsettled_or_invalid_audit_time")
    if type(plan.portfolios) not in (tuple, list) or not plan.portfolios or any(
        type(p) is not Portfolio or type(p.share_classes) is not tuple or not p.share_classes
        for p in plan.portfolios
    ):
        raise ValueError("missing_portfolio_or_share_class")
    names = [p.portfolio_id for p in plan.portfolios]
    classes = [s for p in plan.portfolios for s in p.share_classes]
    if (not all(_text(s) for s in names + classes) or len(set(names)) != len(names)
            or len(set(classes)) != len(classes)):
        raise ValueError("missing_or_duplicate_portfolio_or_share_class")
    ids = set(names)
    if any(s in ids and s != p.portfolio_id for p in plan.portfolios for s in p.share_classes):
        raise ValueError("portfolio_id_is_another_portfolios_share_class")
    basket = plan.benchmark_symbols
    if (type(basket) not in (tuple, list) or not basket or not all(map(_stock, basket))
            or len(set(basket)) != len(basket)):
        raise ValueError("invalid_or_duplicate_benchmark_member")
    return ids, set(basket), datetime.combine(day, SESSION_CLOSE, SHANGHAI), audit


def _positions(row, gaps):
    key = dict(portfolio_id=row.portfolio_id, revision=row.revision)
    if row.complete_a_share_scope is not True:
        gaps.append(dict(**key, reason="incomplete_a_share_scope"))
    expected = row.expected_symbols
    if (type(expected) is not tuple or not all(map(_stock, expected))
            or len(set(expected)) != len(expected)):
        gaps.append(dict(**key, reason="invalid_expected_a_share_scope"))
        return {}
    if type(row.holdings) is not tuple or not all(type(h) is Holding for h in row.holdings):
        gaps.append(dict(**key, reason="invalid_position_list"))
        return {}
    for index, holding in enumerate(row.holdings):
        if not _stock(holding.symbol):
            gaps.append(dict(**key, position_index=index, reason="invalid_position_symbol"))
            return {}
    amounts = {}
    counts = Counter(h.symbol for h in row.holdings)
    for symbol in sorted(set(expected) - counts.keys()):
        gaps.append(dict(**key, symbol=symbol, reason="missing_disclosed_position"))
    for h in row.holdings:
        try:
            if h.symbol not in expected:
                raise ValueError("unexpected_position")
            if counts[h.symbol] != 1:
                raise ValueError("duplicate_position")
            amounts[h.symbol] = _units(h.market_value_cny, "disclosed_value")
        except ValueError as error:
            gaps.append(dict(**key, symbol=h.symbol, reason=str(error)))
    try:
        total = _units(row.expected_total_cny, "disclosed_total", allow_zero=True)
        if sum(amounts.values()) != total:
            raise ValueError("disclosed_total_mismatch")
    except ValueError as error:
        gaps.append(dict(**key, reason=str(error)))
    return amounts


def _filings(plan, names, reports, cutoff, as_of, gaps):
    grouped, used, later = defaultdict(list), {}, []
    visible = []
    for index, row in enumerate(reports):
        if type(row) is not Disclosure:
            gaps.append(dict(disclosure_index=index, reason="invalid_disclosure_row"))
            continue
        observed = _utc(row.first_observed_at)
        if observed is None:
            gaps.append(dict(disclosure_index=index, reason="invalid_first_observation"))
            continue
        if observed > as_of:
            continue
        if observed > cutoff:
            if (_text(row.portfolio_id) and row.portfolio_id in names
                    and row.quarter_end == plan.quarter_end and type(row.revision) is int):
                later.append(dict(portfolio_id=row.portfolio_id, revision=row.revision,
                                  first_observed_at=observed))
            continue
        if not _text(row.portfolio_id):
            gaps.append(dict(disclosure_index=index, reason="invalid_portfolio_id"))
            continue
        if type(row.revision) is not int or row.revision < 1:
            gaps.append(dict(portfolio_id=row.portfolio_id, reason="invalid_revision"))
            continue
        key = dict(portfolio_id=row.portfolio_id, revision=row.revision)
        published = _utc(row.published_at)
        if row.portfolio_id not in names or row.quarter_end != plan.quarter_end:
            gaps.append(dict(**key, reason="unexpected_disclosure"))
        elif (published is None or published > observed
              or published.astimezone(SHANGHAI).date() <= plan.quarter_end):
            gaps.append(dict(**key, reason="invalid_publication_time"))
        else:
            row = replace(row, published_at=published, first_observed_at=observed)
            grouped[row.portfolio_id].append(row)
            visible.append(row)
    totals, evidence = Counter(), []
    for name in sorted(names):
        history = sorted(grouped[name], key=lambda r: r.revision)
        if not history:
            gaps.append(dict(portfolio_id=name, reason="missing_disclosure_at_close"))
            continue
        prior = None
        for i, row in enumerate(history, 1):
            key = dict(portfolio_id=name, revision=row.revision)
            if (not _text(row.source_name) or not _text(row.document_sha256)
                    or not re.fullmatch("[0-9a-f]{64}", row.document_sha256)
                    or row.confirmed is not True or row.currency != "CNY"):
                gaps.append(dict(**key, reason="unconfirmed_disclosure_or_currency"))
            elif row.document_sha256 in used:
                previous = used[row.document_sha256]
                gaps.append(dict(**key, reason="reused_document", previous=previous))
            else:
                used[row.document_sha256] = key
            if row.revision != i or (prior and (
                row.source_name != prior.source_name or row.published_at < prior.published_at
                or row.first_observed_at <= prior.first_observed_at
            )):
                gaps.append(dict(**key, reason="broken_revision_chain"))
                break
            prior = row
            evidence.append(dict(
                **key, source_name=row.source_name, document_sha256=row.document_sha256,
                published_at=row.published_at, first_observed_at=row.first_observed_at,
                selected=i == len(history),
            ))
        else:
            totals.update(_positions(history[-1], gaps))
    return totals, evidence, later, visible


def _cap(row, day, as_of):
    if row.trade_date != day:
        raise ValueError("wrong_valuation_date")
    if row.source_name != "eastmoney" or not _text(row.release_id) or row.currency != "CNY":
        raise ValueError("invalid_cap_source_version_or_currency")
    settled = session_settle_at(day).astimezone(UTC)
    times = (row.observed_at, row.close_observed_at)
    if any(t is None or not settled <= t <= as_of for t in times):
        raise ValueError("invalid_cap_or_close_observation")
    close = _units(row.close, "valuation_close")
    if close != _units(row.trusted_unadjusted_close, "unadjusted_close"):
        raise ValueError("valuation_close_mismatch")
    circulating = _units(row.free_shares_a, "circulating_a_shares", shares=True)
    if circulating > _units(row.total_shares, "total_shares", shares=True):
        raise ValueError("circulating_above_total_shares")
    cap = _units(row.float_market_cap, "float_market_cap")
    if circulating * close != cap:
        raise ValueError("float_market_cap_mismatch")
    return cap


def _caps(plan, basket, valuations, as_of, gaps):
    grouped, caps, normalized = defaultdict(list), {}, []
    for index, row in enumerate(valuations):
        if type(row) is not Valuation or not _stock(row.symbol):
            gaps.append(dict(valuation_index=index, reason="invalid_valuation_row_or_symbol"))
            continue
        if row.symbol not in basket:
            gaps.append(dict(symbol=row.symbol, reason="unexpected_valuation"))
        else:
            row = replace(row, observed_at=_utc(row.observed_at),
                          close_observed_at=_utc(row.close_observed_at))
            grouped[row.symbol].append(row)
            normalized.append(row)
    for symbol in sorted(basket):
        matches = grouped[symbol]
        if len(matches) != 1:
            reason = "duplicate_valuation" if matches else "missing_valuation"
            gaps.append(dict(symbol=symbol, reason=reason))
            continue
        try:
            caps[symbol] = _cap(matches[0], plan.trade_date, as_of)
        except ValueError as error:
            gaps.append(dict(symbol=symbol, reason=str(error)))
    if len({row.release_id for row in normalized if _text(row.release_id)}) > 1:
        gaps.append(dict(reason="mixed_valuation_releases"))
    return caps, normalized


def _members(disclosed, caps):
    total, basket = sum(disclosed.values()), sum(caps.values())
    result = []
    for symbol in sorted(disclosed.keys() | caps.keys()):
        fund = Fraction(disclosed[symbol], total) if symbol in disclosed else None
        market = Fraction(caps[symbol], basket) if symbol in caps else None
        result.append(dict(
            symbol=symbol, disclosed=symbol in disclosed, benchmark_member=symbol in caps,
            disclosed_value_cny=_cny(disclosed.get(symbol)),
            float_market_cap_cny=_cny(caps.get(symbol)),
            disclosed_weight=None if fund is None else _decimal(fund),
            benchmark_weight=None if market is None else _decimal(market),
            overweight=None if fund is None or market is None else _decimal(fund - market),
        ))
    return result


def diagnose(
    *, plan: Comparison, disclosures: Sequence[Disclosure], valuations: Sequence[Valuation],
    as_of: datetime,
) -> dict:
    """Use only revisions seen by the selected close. Audit the settled valuation ex post."""
    names, basket, cutoff, audit = _selection(plan, as_of)
    if any(not isinstance(seq, Sequence) or isinstance(seq, (str, bytes))
           for seq in (disclosures, valuations)):
        raise ValueError("expected_disclosure_and_valuation_sequences")
    gaps = []
    disclosed, evidence, later, visible = _filings(
        plan, names, disclosures, cutoff.astimezone(UTC), audit, gaps,
    )
    caps, valuations = _caps(plan, basket, valuations, audit, gaps)
    if not gaps and not disclosed:
        gaps.append(dict(reason="zero_disclosed_a_share_total"))
    valid = not gaps
    report = dict(
        version=VERSION, research_only=True, diagnostic_only=True, ex_post=True, pit_verified=False,
        execution_eligible=False, full_holdings_inferred=False, market_wide=False,
        evidence_authenticated=False, benchmark_settled_at=session_settle_at(plan.trade_date),
        share_unit="shares", currency="CNY",
        quarter_end=plan.quarter_end, trade_date=plan.trade_date, disclosure_cutoff=cutoff,
        as_of=audit, portfolio_ids=sorted(names), benchmark_symbols=sorted(basket),
        benchmark_basis="circulating_a_shares_times_unadjusted_close", weight_unit="fraction",
        digest_scope="plan_report_and_visible_inputs" if valid else "plan_and_report_only",
        disclosures=evidence, excluded_after_close=later, gaps=gaps,
        status="blocked", members=[], compared_count=None,
        disclosed_total_cny=None, basket_float_market_cap_cny=None,
    )
    if valid:
        overlap = len(disclosed.keys() & caps.keys())
        report.update(
            status="ok" if overlap else "no_overlap", compared_count=overlap,
            valuation_source=valuations[0].source_name, valuation_release=valuations[0].release_id,
            latest_valuation_observed_at=max(v.observed_at for v in valuations),
            latest_close_observed_at=max(v.close_observed_at for v in valuations),
            valuation_observed_after_close=True,
            disclosed_total_cny=_cny(sum(disclosed.values())),
            basket_float_market_cap_cny=_cny(sum(caps.values())),
            members=_members(disclosed, caps),
        )
    payload = [asdict(plan), report]
    if valid:
        payload.extend(([asdict(d) for d in visible], [asdict(v) for v in valuations]))
    data = json.dumps(payload, default=str, sort_keys=True, separators=(",", ":"))
    return dict(report, inputs_sha256=sha256(data.encode()).hexdigest())
