"""Cross-check issuer proposals against the latest per-ten-share histories, never a signal."""

import argparse
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal

from app.data_sources import annual_cash_proposal as source
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    annual_issuer_market as verified,
    audit_annual_cash_extension as extension,
    collect_annual_cash_history as history,
)

PILOT_DIGEST = "2c31098744c01bea330af9cd1a7beb35e3ec64cd6b731977d2d4a0d0882ee277"
LEGACY = {
    "REPORT_DATE": "报告期", "PRETAX_BONUS_RMB": "现金分红-现金分红比例",
    "IMPL_PLAN_PROFILE": "现金分红-现金分红比例描述", "ASSIGN_PROGRESS": "方案进度",
    "EQUITY_RECORD_DATE": "股权登记日", "EX_DIVIDEND_DATE": "除权除息日",
    "NOTICE_DATE": "最新公告日期", "BONUS_IT_RATIO": "送转股份-送转总比例",
}
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ]00:00:00(?:\.000)?)?")
AMOUNT = re.compile(r"(?:0|[1-9][0-9]{0,7})(?:\.[0-9]{1,12})?")


def _date(value):
    if not isinstance(value, str) or not DATE.fullmatch(value):
        raise ValueError("unrecognised distribution date")
    return date.fromisoformat(value[:10]).isoformat()


def _amount(value):
    if value is None:
        return None
    # AKShare stored a JSON number. Do not infer any unprinted precision.
    text = str(value)
    if not AMOUNT.fullmatch(text):
        raise ValueError("invalid distribution amount")
    return Decimal(text)


def _project(row, kind):
    if kind == "native":
        names = {k: k for k in LEGACY}
        clocks = ("PLAN_NOTICE_DATE", "PUBLISH_DATE")
    elif kind == "legacy":
        names = LEGACY
        clocks = ("业绩披露日期", "预案公告日")
    else:
        raise ValueError("unknown distribution history")
    if not (set(names.values()) | set(clocks)) <= row.keys():
        raise ValueError("unrecognised distribution projection")
    data = {key: row[field] for key, field in names.items()}
    paid = _amount(data["PRETAX_BONUS_RMB"])
    per_share = None
    if paid is not None:
        sign, digits, exponent = paid.as_tuple()
        per_share = Decimal((sign, digits, exponent-1))
    return dict(
        report=_date(data["REPORT_DATE"]), amount_per_ten=paid,
        dps=per_share, progress=data["ASSIGN_PROGRESS"],
        stock_per_ten=_amount(data["BONUS_IT_RATIO"]), description=data["IMPL_PLAN_PROFILE"],
        record=data["EQUITY_RECORD_DATE"], ex_date=data["EX_DIVIDEND_DATE"],
        latest=data["NOTICE_DATE"], vendor_dates={k: row[k] for k in clocks},
    )


def _status(value, rows):
    if len(rows) != 1:
        return "missing_period" if not rows else "multiple_versions"
    row = rows[0]
    if row["progress"] != "实施分配" or row["dps"] is None:
        return "not_comparable"
    if (
        not row["record"] or not row["ex_date"]
        or not row["report"] < _date(row["record"]) < _date(row["ex_date"])
    ):
        return "invalid_execution_dates"
    if row["stock_per_ten"]:
        return "concurrent_stock_distribution"
    if value is None:
        return "current_amount_only"
    return "same" if row["dps"] == value else "changed"


def _history(key, found):
    symbol, year = key
    if symbol not in found:
        return dict(key=key, records=[], status="missing_history")
    kind, batch, sha, records = found[symbol]
    if kind not in {"legacy", "native"}:
        raise ValueError("unknown distribution history")
    field = "REPORT_DATE" if kind == "native" else LEGACY["REPORT_DATE"]
    period = f"{year}-12-31"
    rows = [_project(r, kind) for r in records if _date(r.get(field)) == period]
    return dict(
        key=key, status=_status(None, rows),
        kind=kind, history_batch=batch, history_sha256=sha, records=rows,
    )


def compare(key, amount, found):
    """Compare a printed current amount only. A missing record never confirms zero."""
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
        raise ValueError("explicit current dividend required")
    row = _history(key, found)
    row["proposal"] = amount
    if row["status"] == "current_amount_only":
        row["status"] = _status(amount, row["records"])
    return row


def coverage():
    """Inventory end-of-year vendor fields without manufacturing any proposal."""
    _, found, proof = history.load(full=True)
    scopes = history.scopes
    keys = sorted(
        set(history.annual_stock_scope.read(scopes.PRIMARY))
        | set(history.bank_stock_scope.read(scopes.BANK))
    )
    checks = [_history(k, found) for k in keys]
    return dict(
        history=proof, statuses=Counter(c["status"] for c in checks),
        keys=len(keys), coverage_sha256=store.digest(checks), signal_input=False,
        research_only=True, diagnostic_only=True, pit_verified=False, automatic_promotion=False,
        unresolved=[
            (c["key"], c["status"]) for c in checks if c["status"] != "current_amount_only"
        ],
    )


def _pilot():
    scopes = history.scopes
    ordinary = history.annual_stock_scope.read(scopes.PRIMARY)
    banks = history.bank_stock_scope.read(scopes.BANK)
    wanted = {(s, y) for s in history.PILOT for y in (2023, 2024, 2025)}
    with verified._guard():
        originals = issuer.catalog(ordinary)[0]
        all_files = {**originals, **issuer.catalog(banks)[0]}
        directory = {k: all_files[k] for k in wanted}
        batches = issuer.existing(directory)[2]
    window, projection = extension.version_window(ordinary, directory=originals)
    lookup = {ids[0]: k for k, ids in batches.items() if len(ids) == 1}
    if len(lookup) != 24:
        raise ValueError("incomplete pilot")
    signatures, out = [], {}
    for batch, cap in verified._read(sorted(lookup)):
        key = lookup[batch]
        event = directory[key]
        end = window.get(key, event).invalidated
        if event.status != "matched" or end is not None and end <= event.day:
            raise ValueError("unavailable initial pilot version")
        body, fingerprint, metadata, _ = verified.filing(event, cap)
        signatures.append((key, batch, fingerprint, event.day, metadata))
        report = source.parse(verified.source.extract(body), *key)
        if report.issues or report.status not in {"proposed", "zero"}:
            raise ValueError("unresolved pilot proposal")
        current = report.final_dps if report.final_dps is not None else report.annual_plan_dps
        out[key] = dict(
            proposal=current, annual=report.annual_dps, interim=report.interim_dps,
            status=report.status, basis="final" if report.final_dps is not None else "plan",
            announced=event.day, invalidated=end, batch=batch, pdf_sha256=fingerprint,
            document_evidence=report.evidence_sha256, pages=report.pagenos,
        )
    if set(out) != wanted or store.digest(sorted(signatures)) != PILOT_DIGEST:
        raise ValueError("changed pilot receipts")
    return out, projection


def reconcile(proposals, found):
    comparisons = []
    for k, meta in sorted(proposals.items()):
        row = compare(k, meta["proposal"], found)
        comparisons.append(dict(row, filing=meta))
    return dict(
        research_only=True, diagnostic_only=True, pit_verified=False, signal_input=False,
        automatic_promotion=False, status=Counter(v["status"] for v in comparisons),
        comparisons_sha256=store.digest(comparisons), comparisons=comparisons,
    )


def audit():
    proposals, projection = _pilot()
    _, found, proof = history.load()
    return dict(
        reconcile(proposals, found), history=proof, filing_receipts=PILOT_DIGEST, screen=projection,
    )


def extended(*, details=False):
    """Never promote the data used to explain subsequent implementation differences."""
    rows, scope = extension.audit(extension.read())
    proposals = {}
    for key, row in sorted(rows.items()):
        proposal = row.proposal
        if not proposal or proposal.current_dps is None:
            continue
        proposals[key] = dict(
            proposal=proposal.current_dps, per=proposal.current.per, amount=proposal.current.amount,
            pages=proposal.current.pages, status=proposal.current.status, announced=row.day,
            invalidated=row.invalidated, batch=row.batch_id, filing=proposal.evidence_sha256,
            flags=proposal.period_flags, issues=proposal.issues,
        )
    _, found, proof = history.load(full=True)
    report = reconcile(proposals, found)
    evidence = report["comparisons"]
    report.update(
        history=proof, scope=scope, checked=len(evidence), unavailable=len(rows)-len(evidence),
        zero=Counter(v["status"] for v in evidence if v["proposal"] == 0),
        positive=Counter(v["status"] for v in evidence if v["proposal"] > 0),
    )
    if not details:
        del report["comparisons"]
        report["exceptions"] = [
            v for v in evidence if v["status"] not in ("same", "missing_period")
        ]
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--coverage", action="store_true")
    group.add_argument("--extended", action="store_true")
    args = parser.parse_args()
    result = coverage() if args.coverage else extended() if args.extended else audit()
    print(json.dumps(result, default=str, ensure_ascii=False))
