"""Compare the issuer's as-published figures to subsequent vendor observations.

Offline quality diagnostics only. Never change historical evidence, candidate
eligibility, filing dates or policy decisions based on a later vendor value.
"""

from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal, Inexact, localcontext
from itertools import combinations

from scripts.ingest import (
    annual_crosscheck_market as check,
    annual_evidence as store,
    annual_financial_market as annual,
    annual_gap_market as gap,
    annual_issuer_market as issuer,
)

VERSION = "issuer_vendor_annual_comparison_v1"
CORE = (check.PARENT, "act_cash_flow_net")
SHARED = (*CORE, "assets_total", check.EPS)
OTHER = {"revenue": "OPERATE_INCOME", "adjusted_parent_profit": "DEDUCT_PARENT_NETPROFIT"}
FIELDS = {"hithink": SHARED, "eastmoney": (*SHARED, *OTHER)}


def _decimal(value):
    if value is not None and (
        type(value) is not Decimal or not value.is_finite()
        or value.adjusted() > 32 or value.as_tuple().exponent < -18
    ):
        raise ValueError("invalid annual comparison amount")
    return value


def _paths(row, vendor, field):
    """All routes to an amount from one vendor. Copies do not provide extra votes."""
    if vendor == "hithink":
        return {(vendor, gap.FIELDS[field]): row[vendor][field]}
    if field in OTHER:
        return {
            (source, "income"): row[name].get(OTHER[field])
            for source, name in (("eastmoney", "eastmoney_other"), ("f10", "f10_other"))
        }
    paths = {("f10", gap.FIELDS[field]): row["f10"][field]}
    if field in check.DIRECT:
        paths["eastmoney", gap.FIELDS[field]] = row["dmsk"][field]
    if field in (check.EPS, check.PARENT):
        paths["eastmoney", "summary"] = row["summary"][field]
    return paths


def _compare(row, vendor, field, issued):
    if issued is None:
        return "missing_original"
    if row is None:
        return "outside_vendor_scope"
    if vendor == "eastmoney" and "issuer_conflict" in row["issues"]:
        return "issuer_conflict"
    values = _paths(row, vendor, field)
    shown = [_decimal(v) for v in values.values() if v is not None]
    if not shown:
        return "missing_vendor"
    if any(p in row["blocked_tables"] and v is not None for p, v in values.items()):
        return "blocked"
    unit = annual.EPS_UNIT if field == check.EPS else annual.CENT
    if any(not annual._match(x, y, unit) for x, y in combinations(shown, 2)):
        return "same_source_conflict"
    if not all(annual._match(issued, v, unit) for v in shown):
        return "mismatch"
    return "exact" if all(issued == v for v in shown) else "rounded"


def _vector(states, columns):
    results = {states[col] for col in columns}
    if results <= check.ACCEPT:
        return "agree"
    if "mismatch" in results:
        return "disagree"
    return "insufficient"


def _case(key, origin, event, row, *, bank=False):
    report = origin.report
    if (
        key != (report.symbol, report.year) or key != (event.symbol, event.year)
        or event.status != "matched" or origin.day != event.day
        or bank and getattr(report, "basis", None) != "group"
        or not date(key[1], 12, 31) < origin.day <= origin.received
        or row is not None and (
            (row["symbol"], row["year"]) != key or row["diagnostic_only"] is not True
            or row["pit_verified"] is not False
        )
    ):
        raise ValueError("unexpected identity, date or scope in issuer comparison")
    states, vectors = {}, {}
    core = (check.PARENT,) if bank else CORE
    target = "parent" if bank else "profit_cash"
    for vendor, columns in FIELDS.items():
        statuses = {
            field: _compare(row, vendor, field, _decimal(getattr(report, field)))
            for field in (core if bank else columns)
        }
        states[vendor] = statuses
        vectors[vendor + "_" + target] = _vector(statuses, core)
        if not bank:
            vectors[vendor + "_shared"] = _vector(statuses, SHARED)
    if not bank:
        vectors["eastmoney_strategy"] = _vector(states["eastmoney"], issuer.CURRENT)
    both = tuple(vendor + "_" + target for vendor in FIELDS)
    if all(vectors[n] == "agree" for n in both):
        confirmed = all(row["states"][name]["confirmed"] for name in core)
        vectors["both_"+target] = "agree" if confirmed else "vendors_disagree_or_blocked"
    elif any(vectors[n] == "disagree" for n in both):
        vectors["both_"+target] = "disagree"
    else:
        vectors["both_"+target] = "insufficient"
    return dict(
        filing_batch=origin.batch_id, filing_sha256=origin.sha256, announcement=origin.day,
        subsequent_notice=event.invalidated, states=states, vectors=vectors,
    )


def compare(market, vendor_market):
    """Return counts and individually traceable exceptions. No cross-year substitution."""
    market.verify()
    vendor = vendor_market.proof
    bank = market.proof["version"] == issuer.BANK_VERSION
    if (
        market.proof["version"] not in (issuer.VERSION, issuer.BANK_VERSION)
        or vendor["version"] != gap.VERSION or vendor["diagnostic_only"] is not True
        or vendor["automatic_promotion"] is not False or vendor["pit_verified"] is not False
    ):
        raise ValueError("unexpected annual supplier scope")
    counts, vectors, details = defaultdict(Counter), defaultdict(Counter), {}
    exceptions = defaultdict(list)
    with localcontext(Context(prec=128)) as ctx:
        ctx.traps[Inexact] = True
        for key, origin in sorted(market.originals.items()):
            record = _case(
                key, origin, market.directory[key], vendor_market.lookup(*key), bank=bank,
            )
            label = f"{key[0]}/{key[1]}"
            details[label] = record
            for name, values in record["states"].items():
                for field, state in values.items():
                    counts[name + "." + field][state] += 1
                    if state not in check.ACCEPT:
                        exceptions[state + "." + name + "." + field].append(label)
            for name, state in record["vectors"].items():
                vectors[name][state] += 1
    if any(c.total() != len(details) for c in (*counts.values(), *vectors.values())):
        raise ValueError("unreconciled annual issuer comparison")
    return dict(
        version=VERSION, diagnostic_only=True, research_only=True, pit_verified=False,
        automatic_promotion=False, stock_years=len(market.directory), verified=len(details),
        without_original=len(market.directory)-len(details),
        origin_version=market.proof["version"], origin_sha256=market.proof["values_sha256"],
        vendor_sha256=vendor["comparison_sha256"],
        fields=dict(counts), vectors=dict(vectors), exceptions=dict(exceptions), by_key=details,
        comparison_sha256=store.digest(details),
    )
