"""Reconcile raw list snapshots without making historical eligibility decisions."""

import re
from collections import Counter, defaultdict
from datetime import date, datetime

from sqlalchemy.orm import Session

from app.repositories.raw.delist_probe import evidence
from app.services.delist_probe import verify

# IDs are pinned for the six-window baseline. They are never "latest" by implication.
BASELINE = (11234, 11516, 11517)


def _day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None


def reconcile(tushare: list[dict], sh: list[dict], sz: list[dict]) -> list[dict]:
    candidates = defaultdict(list)
    for exchange, rows, code in (("SH", sh, "公司代码"), ("SZ", sz, "证券代码")):
        for row in rows:
            candidates[f"{row[code]}.{exchange}"].append(row)
    occurrences = Counter(r["ts_code"] for r in tushare)
    results = []
    for row in tushare:
        symbol = row["ts_code"]
        listed, exited = _day(row["list_date"]), _day(row["delist_date"])
        matches = candidates[symbol]
        result = {
            "symbol": symbol,
            "list_date": listed,
            "candidate_exit": exited,
            "name_at_capture": row["name"],
        }
        if not listed or not exited or listed >= exited:
            reason = "invalid_dates"
        elif not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol) or occurrences[symbol] != 1:
            reason = "identity_review"
        elif symbol.endswith(".BJ"):
            reason = "verify_board_and_code_history"
        elif len(matches) != 1:
            reason = "missing_or_ambiguous_exchange_match"
            result["exchange_candidates"] = matches
        else:
            other = matches[0]
            result["exchange_list_date"] = _day(other["上市日期"])
            if symbol.endswith(".SH"):
                result["suspension_date"] = _day(other.get("暂停上市日期"))
                reason = "sh_requires_delisting_notice"
            else:
                result["termination_date"] = _day(other.get("终止上市日期"))
                reason = (
                    "sz_dates_agree"
                    if (listed, exited)
                    == (result["exchange_list_date"], result["termination_date"])
                    else "sz_date_discrepancy"
                )
        results.append({**result, "review": reason})
    return results


def audit_lists(db: Session, ids: tuple[int, ...] = BASELINE, *, details=False) -> dict:
    sources = ("tushare", "akshare_exchange", "akshare_exchange")
    snapshots = {s.id: (s, b) for s, b in evidence(db, "delist_evidence", ids=ids)}
    if len(snapshots) != 3 or len(ids) != 3:
        raise ValueError("expected three distinct delist snapshots")
    lists, references = [], []
    for key, source, exchange in zip(ids, sources, (None, "SH", "SZ"), strict=True):
        snap, batch = snapshots[key]
        content = dict(snap.raw_payload)
        captured = content.pop("observed_at_utc")
        params = batch.request_params
        endpoint = f"stock_info_{exchange.lower()}_delist" if exchange else "stock_basic"
        if (
            content["exchange"] != exchange
            or params["exchange"] != exchange
            or params["endpoint"] != endpoint
            or snap.snapshot_date != _day(captured)
            or content["source"] != ("akshare" if exchange else "tushare")
            or captured != params["observed_at_utc"]
            or not content["rows"]
            or params["date_semantics"]
            != ("suspension_date" if exchange == "SH" else "delist_date")
        ):
            raise ValueError(f"unexpected lifecycle source or date semantics for {key}")
        verify(snap, batch, source, content, len(content["rows"]))
        lists.append(content["rows"])
        references.append(
            {
                "snapshot_id": key,
                "batch_id": batch.id,
                "observed_at": captured,
                "sha256": snap.row_hash,
            }
        )
    rows = reconcile(*lists)
    report = {
        "sources": references,
        "candidates": len(rows),
        "review_counts": dict(Counter(r["review"] for r in rows)),
        "publication_scope": "raw_only",
        "pit_verified": False,
    }
    if details:
        report["rows"] = rows
    return report
