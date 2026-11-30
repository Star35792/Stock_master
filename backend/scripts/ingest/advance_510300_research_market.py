"""Acquire one settled 510300 session for the frozen ETF research cohort."""

from __future__ import annotations

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import duckdb
import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.data_sources import DailyBarRecord
from app.models.market import DailyBarSourceCompare
from app.models.raw import RawDailyBar
from app.repositories.market import (
    DailyBarRepository,
    SecurityRepository,
    TradingCalendarRepository,
)
from app.repositories.raw import RawDailyBarImportRepository
from app.services.daily_bar_market_builder import DailyBarMarketBuildService
from app.services.hithink_collection import _to_raw_daily_bar
from app.utils.duckdb_write_lock import duckdb_write_lock
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest.collect_510300_research_evidence import (
    END,
    SYMBOL,
    TENCENT_URL,
    exact_prices,
    store,
)
from scripts.ingest.review_510300_cash_distribution import (
    PEER_URL,
    SSE_HOST,
    approved_distributions,
    check_peer,
    evidence,
    load_manifest,
    publish_distribution,
)

DATASET = "etf_510300_forward_evidence"
SINA_SOURCE = "sina_510300_settled"
TENCENT_SOURCE = "tencent_510300_settled"
NOTICE_SOURCE = "sse_510300_announcement_check"
SINA_URL = "https://finance.sina.com.cn/realstock/company/sh510300/hisdata_klc2/klc_kl.js"
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_PAGE = "https://www.sse.com.cn/disclosure/fund/announcement/index.shtml"
SSE_SUSPENSION = "https://query.sse.com.cn/sseQuery/commonSoaQuery.do"
SSE_SUSPENSION_PAGE = "https://www.sse.com.cn/disclosure/dealinstruc/suspension/fund/"
EASTMONEY_URL = "https://api.fund.eastmoney.com/f10/JJGG"
NOTICE_START = date(2026, 1, 1)
KNOWN_NOTICE = "/disclosure/fund/announcement/c/new/2026-01-12/510300_20260112_VTCZ.pdf"
REVIEW_REQUIRED = re.compile(
    "分红|收益分配|除权|除息|折算|拆分|合并|停牌|复牌|终止上市|清算|更正|修订|取消"
)
DIVIDEND_NOTICE = re.compile("分红|收益分配")
MAX_PAGES = 8
PRICE_FIELDS = ("open", "high", "low", "close", "volume", "amount")


def _body(
    url: str, *, params: dict | None = None, referer: str = "", byte_limit: int = 262_144,
) -> bytes:
    headers = {"Referer": referer} if referer else {}
    with httpx.stream("GET", url, params=params, headers=headers, timeout=12) as response:
        response.raise_for_status()
        content = bytearray()
        for block in response.iter_bytes():
            content.extend(block)
            if len(content) > byte_limit:
                raise ValueError("provider response exceeds the single-fund bound")
    return bytes(content)


def fetch_sina_history() -> list[dict]:
    from akshare.fund.fund_etf_sina import hk_js_decode, py_mini_racer

    content = _body(SINA_URL, byte_limit=262_144).decode("ascii")
    match = re.match(r'^\s*var\s+KLC_K2_sh510300\s*=\s*"([A-Za-z0-9+/=]+)"\s*;', content)
    if not match:
        raise ValueError("unexpected Sina ETF history envelope")
    # Run only the installed decoder. The vendor string is its data argument.
    with py_mini_racer.MiniRacer() as decoder:
        decoder.eval(hk_js_decode)
        decoded = decoder.call("d", match[1])
    if not isinstance(decoded, list) or len(decoded) > 5000:
        raise ValueError("unexpected Sina ETF decoded history")
    return decoded


def fetch_sina(day: date) -> dict:
    decoded = fetch_sina_history()
    rows = [row for row in decoded if row["date"][:10] == str(day)]
    if len(rows) != 1:
        raise ValueError("Sina does not provide one exact settled session")
    return rows[0]


def fetch_tencent(day: date) -> list:
    params = {"param": f"sh510300,day,{day},{day},1,"}
    payload = json.loads(_body(TENCENT_URL, params=params))
    instrument = payload["data"]["sh510300"]
    if payload["code"] != 0 or any(key in instrument for key in ("qfqday", "hfqday")):
        raise ValueError("Tencent did not return the unadjusted day series")
    rows = instrument["day"]
    if len(rows) != 1 or len(rows[0]) < 6 or rows[0][0] != str(day):
        raise ValueError("Tencent does not provide one exact settled session")
    return rows[0]


def _sse_notices(end: date) -> list[dict]:
    result = []
    expected_total = None
    page_size = 25
    for page in range(1, MAX_PAGES + 1):
        params = {
            "sqlId": "COMMON_PL_JJXX_JJGG_NEW_L", "type": "inParams", "SECURITY_CODE": "510300",
            "START_DATE": str(NOTICE_START), "END_DATE": str(end), "DATE_DESC": 1,
            "isPagination": "true", "pageHelp.pageSize": page_size, "pageHelp.pageNo": page,
            "pageHelp.beginPage": page, "pageHelp.endPage": page, "pageHelp.cacheSize": 1,
        }
        payload = json.loads(_body(SSE_URL, params=params, referer=SSE_PAGE))
        info, rows = payload["pageHelp"], payload["result"]
        total = info["total"]
        pages = (total + page_size - 1) // page_size
        expected_total = total if expected_total is None else expected_total
        if (
            payload["actionErrors"] or payload["fieldErrors"] or total != expected_total
            or info["pageNo"] != page or info["pageSize"] != page_size
            or info["pageCount"] != pages or pages > MAX_PAGES
            or info["data"] != rows or len(rows) != min(page_size, total - len(result))
        ):
            raise ValueError("incomplete SSE fund announcement pages")
        for index, row in enumerate(rows, len(result) + 1):
            announced = date.fromisoformat(row["SSEDATE"])
            if (
                row["SECURITY_CODE"] != "510300" or not NOTICE_START <= announced <= end
                or int(row["NUM"]) != index or not row["TITLE"].strip()
                or not row["URL"].startswith("/disclosure/fund/announcement/")
            ):
                raise ValueError("unexpected SSE announcement identity")
        result.extend(rows)
        if len(result) == total:
            return result
    raise ValueError("SSE fund announcement bound reached")


def _eastmoney_distributions(end: date) -> list[dict]:
    params = {"fundcode": "510300", "pageIndex": 1, "pageSize": 30, "type": 2}
    payload = json.loads(_body(
        EASTMONEY_URL, params=params, referer="https://fundf10.eastmoney.com/jjgg_510300.html",
    ))
    rows = payload["Data"]
    if (
        payload["ErrCode"] != 0 or payload["TotalCount"] != len(rows)
        or payload["PageIndex"] != 1 or payload["PageSize"] != 30
        or not rows or any(row["FUNDCODE"] != "510300" for row in rows)
    ):
        raise ValueError("incomplete Eastmoney fund distribution reference")
    return [
        row for row in rows
        if NOTICE_START <= date.fromisoformat(row["PUBLISHDATEDesc"]) <= end
    ]


def dividend_dates() -> list[dict]:
    import pandas as pd

    body = _body(PEER_URL, referer=PEER_URL)
    expected = {"权益登记日", "除息日", "分红发放日", "每10份分红"}
    tables = [table for table in pd.read_html(BytesIO(body), encoding="utf-8")
              if expected <= set(table.columns)]
    if len(tables) != 1 or not 1 <= len(tables[0]) <= 200:
        raise ValueError("Eastmoney did not return one bounded 510300 distribution table")
    return json.loads(tables[0].to_json(orient="records", force_ascii=False))


def _sse_suspensions(day: date) -> list[dict]:
    params = {
        "sqlId": "SSE_PL_JYTS_TFPXX_JJ", "secCode": "510300", "startDate": f"{day:%Y%m%d}",
        "endDate": f"{day:%Y%m%d}", "stopReason": "", "order": "startStopDate|desc,secCode|asc",
        "isPagination": "true", "pageHelp.pageSize": 25, "pageHelp.pageNo": 1,
        "pageHelp.beginPage": 1, "pageHelp.endPage": 1, "pageHelp.cacheSize": 1,
    }
    payload = json.loads(_body(SSE_SUSPENSION, params=params, referer=SSE_SUSPENSION_PAGE))
    rows, pages = payload["result"], payload["pageHelp"]
    if (
        payload["actionErrors"] or payload["fieldErrors"] or rows != pages["data"]
        or pages["pageNo"] != 1 or pages["pageSize"] != 25 or pages["pageCount"] > 1
        or pages["total"] != len(rows)
        or any(row["secCode"] != "510300" for row in rows)
    ):
        raise ValueError("incomplete SSE fund trading suspension evidence")
    return rows


def check_announcements(day: date) -> dict:
    sse, eastmoney = _sse_notices(day), _eastmoney_distributions(day)
    suspensions = _sse_suspensions(day)
    relevant = [
        {"date": row["SSEDATE"], "title": row["TITLE"], "path": row["URL"]}
        for row in sse if REVIEW_REQUIRED.search(row["TITLE"])
    ]
    control_day = "2026-01-12"
    if not any(item["path"] == KNOWN_NOTICE and item["date"] == control_day for item in relevant):
        raise ValueError("SSE announcement scan did not find the known distribution")
    sse_distribution_days = {
        item["date"] for item in relevant if DIVIDEND_NOTICE.search(item["title"])
    }
    other_days = {row["PUBLISHDATEDesc"] for row in eastmoney}
    pending = [item for item in relevant if item["path"] != KNOWN_NOTICE]
    digest = sha256(json.dumps(sse, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "since": str(NOTICE_START), "through": str(day), "sse_count": len(sse),
        "sse_rows_sha256": digest, "sse_distribution_dates": sorted(sse_distribution_days),
        "eastmoney_distribution_dates": sorted(other_days),
        "eastmoney_ids": sorted(row["ID"] for row in eastmoney),
        "eastmoney_notice_refs": sorted((row["PUBLISHDATEDesc"], row["ID"]) for row in eastmoney),
        "events_to_review": pending,
        "exchange_suspensions": suspensions,
        "status": (
            "checked_no_unreviewed_event"
            if not pending and not suspensions and sse_distribution_days == other_days
            else "requires_event_review"
        ),
    }


def _reviewed_announcements(connection, assessment: dict) -> dict:
    pending = assessment.get("events_to_review", [])
    if assessment["exchange_suspensions"] or (
        assessment["sse_distribution_dates"] != assessment["eastmoney_distribution_dates"]
    ):
        return assessment
    approved = approved_distributions(connection, END, datetime.now(SHANGHAI), None)
    by_path = {item["path"]: item for item in approved.values()
               if item["date"] <= assessment["through"]}
    if not by_path:
        return assessment
    present_paths = {notice["path"] for notice in pending}
    remaining = [{"path": path, "date": match["date"], "title": match["title"],
                  "review_reason": "previously_approved_notice_missing"}
                 for path, match in by_path.items() if path not in present_paths]
    resolved = []
    details = dividend_dates() if by_path.keys() & present_paths else []
    for notice in pending:
        match = by_path.get(notice["path"])
        if match is None or any(match[key] != notice[key] for key in ("date", "title")):
            remaining.append(notice)
            continue
        peer_ids = [value for day, value in assessment["eastmoney_notice_refs"]
                    if day == match["date"]]
        detail_rows = [row for row in details if row["除息日"][:10] == match["ex_date"]]
        try:
            if peer_ids != [match["peer_notice_id"]] or len(detail_rows) != 1:
                raise ValueError("peer distribution identity is missing or changed")
            check_peer({**match, "announced_date": match["date"]}, {
                "index": {"FUNDCODE": "510300", "ID": peer_ids[0],
                          "PUBLISHDATEDesc": match["date"]},
                "detail": detail_rows[0],
            })
        except (ValueError, KeyError, TypeError, InvalidOperation):
            remaining.append({**notice, "review_reason": "peer_distribution_changed"})
            continue
        body = _body(SSE_HOST + match["path"], byte_limit=512_000)
        observed_hash = sha256(body).hexdigest()
        if observed_hash != match["pdf_sha256"]:
            remaining.append({**notice, "observed_pdf_sha256": observed_hash})
            continue
        resolved.append(match)
    return {
        **assessment, "events_to_review": remaining, "reviewed_distributions": resolved,
        "status": "requires_event_review" if remaining else "checked_no_unreviewed_event",
    }


def _records(day: date, sina: dict, tencent: list) -> tuple[DailyBarRecord, DailyBarRecord]:
    sina_prices = [str(sina[key]) for key in PRICE_FIELDS[:4]]
    left, = exact_prices([[str(day), *sina_prices]], (1, 2, 3, 4)).values()
    right, = exact_prices([tencent], (1, 3, 4, 2)).values()
    if sina["date"][:10] != str(day) or tencent[0] != str(day) or left != right:
        raise ValueError(f"ETF quote sources disagree on the exact four prices for {day}")
    volume, amount = (Decimal(str(sina[key])) for key in PRICE_FIELDS[4:])
    if not all(value.is_finite() and value > 0 for value in (volume, amount)):
        raise ValueError("Sina quote lacks positive settled volume or amount")
    if not left[2] <= amount / volume <= left[1]:
        raise ValueError("Sina amount and volume disagree with the settled price range")
    return (
        DailyBarRecord(SYMBOL, day, "none", *left, volume=volume, amount=amount),
        DailyBarRecord(SYMBOL, day, "none", *right),
    )


def _publish(
    db: Session, day: date, records: tuple[DailyBarRecord, DailyBarRecord], receipts: dict,
) -> dict:
    market = DailyBarRepository()
    existing = market.get_by_key(db, symbol=SYMBOL, trade_date=day, adjust_type="none")
    repository = RawDailyBarImportRepository()
    selected_raw = []
    for name, record in zip((SINA_SOURCE, TENCENT_SOURCE), records, strict=True):
        evidence = {"quote_receipt_id": receipts[name]["id"],
                    "notice_receipt_id": receipts[NOTICE_SOURCE]["id"]}
        candidate = _to_raw_daily_bar(
            batch_id=0, source_name=name, source_type="api", source_priority=50,
            record=DailyBarRecord(
                SYMBOL, day, "none", *(getattr(record, field) for field in PRICE_FIELDS),
                raw_payload=evidence,
            ),
            security_type="etf",
        )
        latest = db.scalar(select(RawDailyBar).where(
            RawDailyBar.source_name == name, RawDailyBar.symbol == SYMBOL,
            RawDailyBar.trade_date == day, RawDailyBar.adjust_type == "none",
        ).order_by(RawDailyBar.imported_at.desc(), RawDailyBar.id.desc()).limit(1))
        if latest is not None:
            if latest.raw_payload != evidence or latest.row_hash != candidate.row_hash:
                raise ValueError("existing normalized ETF evidence conflicts")
            selected_raw.append(latest)
            continue
        if existing is not None:
            raise ValueError("existing ETF market row lacks this verified provenance")
        batch = repository.create_batch(
            db, batch_no=f"etf_forward_{uuid4().hex}", source_name=name, source_type="api",
            dataset="daily_bar", request_params={"symbol": SYMBOL, "date": str(day), **evidence},
        )
        candidate.batch_id = batch.id
        repository.add_daily_bar(db, candidate)
        repository.finish_batch(
            db, batch, status="success", row_count=1, accepted_count=1, rejected_count=0,
        )
        db.flush()
        selected_raw.append(candidate)
    primary, peer = selected_raw
    if any(row.imported_at < session_settle_at(day) for row in selected_raw):
        raise ValueError("normalized ETF input was recorded before settlement")
    if existing is None:
        result = DailyBarMarketBuildService().build_from_raw(
            db, symbols=[SYMBOL], start_date=day, end_date=day, adjust_type="none",
            source_name=SINA_SOURCE, commit=False,
        )
        if result.trusted_count != 1:
            raise ValueError("public builder did not produce one trusted ETF quotation")
    winner = market.get_by_key(db, symbol=SYMBOL, trade_date=day, adjust_type="none")
    comparison = db.scalar(select(DailyBarSourceCompare).where(
        DailyBarSourceCompare.symbol == SYMBOL, DailyBarSourceCompare.trade_date == day,
        DailyBarSourceCompare.adjust_type == "none", DailyBarSourceCompare.raw_id_a == primary.id,
        DailyBarSourceCompare.raw_id_b == peer.id, DailyBarSourceCompare.is_conflict.is_(False),
        DailyBarSourceCompare.source_a == SINA_SOURCE,
        DailyBarSourceCompare.source_b == TENCENT_SOURCE,
    ))
    if (
        winner is None or winner.selected_raw_id != primary.id or winner.source_count < 2
        or winner.source_name != SINA_SOURCE
        or winner.quality_status != "trusted" or winner.is_suspect or winner.security_type != "etf"
        or winner.updated_at < max(row.imported_at for row in selected_raw) or comparison is None
        or any(getattr(winner, field) != getattr(records[0], field) for field in PRICE_FIELDS)
    ):
        raise ValueError("ETF market publication failed identity, timestamp, or provenance checks")
    return {
        "status": "market_row_reused" if existing is not None else "market_published",
        "market_id": winner.id, "selected_raw_id": primary.id, "peer_raw_id": peer.id,
        "comparison_id": comparison.id, "market_available_at": winner.updated_at,
    }


def run(day: date, *, publish: bool) -> dict:
    if publish and (day <= END or datetime.now(SHANGHAI) < session_settle_at(day)):
        raise ValueError("publication requires a new settled observation session")
    jobs = {
        SINA_SOURCE: fetch_sina, TENCENT_SOURCE: fetch_tencent, NOTICE_SOURCE: check_announcements,
    }
    captured, errors = {}, {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(fetch, day) for name, fetch in jobs.items()}
        for name, future in futures.items():
            try:
                captured[name] = future.result()
            except (ValueError, KeyError, TypeError, httpx.HTTPError) as error:
                errors[name] = str(error)
    summary = {"symbol": SYMBOL, "trade_date": day, "source_errors": errors}
    assessment = captured.get(NOTICE_SOURCE, {})
    records = None
    if SINA_SOURCE in captured and TENCENT_SOURCE in captured:
        try:
            records = _records(day, captured[SINA_SOURCE], captured[TENCENT_SOURCE])
        except (InvalidOperation, KeyError, TypeError, ValueError) as error:
            errors["reconciliation"] = str(error)
    if records is not None:
        summary["ohlc"] = {field: getattr(records[0], field) for field in PRICE_FIELDS[:4]}
    summary["announcement_check"] = assessment
    if not publish:
        if "eastmoney_notice_refs" in assessment:
            with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
                summary["announcement_check"] = assessment = _reviewed_announcements(
                    connection, assessment,
                )
        ready = not errors and records is not None and (
            assessment.get("status") == "checked_no_unreviewed_event"
        )
        return {**summary, "status": "probe_passed" if ready else "probe_blocked"}

    from app.database.session import SessionLocal

    sources = {SINA_SOURCE: SINA_URL, TENCENT_SOURCE: TENCENT_URL, NOTICE_SOURCE: SSE_URL}
    with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
        if day not in TradingCalendarRepository().get_open_dates(db, exchange="SH", dates={day}):
            raise ValueError("the ETF publication date is not in the trusted Shanghai calendar")
        master = SecurityRepository().get_by_symbol(db, symbol=SYMBOL)
        if (master is None or (master.exchange, master.currency, master.security_type) != (
            "SH", "CNY", "etf",
        ) or master.list_date is None or master.list_date > day):
            raise ValueError("the ETF security identity is unavailable")
        base = DailyBarRepository().get_by_key(
            db, symbol=SYMBOL, trade_date=END, adjust_type="none",
        )
        if base is None or base.quality_status != "trusted":
            raise ValueError("the frozen ETF baseline is absent from the same control-plane read")
        if "eastmoney_notice_refs" in assessment:
            try:
                native = db.connection().connection.driver_connection
                assessment = _reviewed_announcements(native, assessment)
            except (ValueError, KeyError, TypeError, OSError, duckdb.Error,
                    httpx.HTTPError) as error:
                errors["distribution_review"] = str(error)
            captured[NOTICE_SOURCE] = summary["announcement_check"] = assessment
        receipts = {
            name: store(db, name, sources[name], [raw], dataset=DATASET, start=day, end=day)
            for name, raw in captured.items()
        }
        db.commit()
        summary["raw_receipts"] = receipts
        if errors or records is None or assessment.get("status") != "checked_no_unreviewed_event":
            return {**summary, "status": "retained_raw_only"}
        try:
            publication = _publish(db, day, records, receipts)
            db.commit()
        except (ValueError, SQLAlchemyError) as error:
            db.rollback()
            return {**summary, "status": "publication_blocked", "reason": str(error)}
        return {**summary, **publication}


def _choose_day(requested: date | None, now: datetime) -> date:
    day = now.date()
    cutoff = day if now >= session_settle_at(day) else day - timedelta(days=1)
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        row = connection.execute(
            """
            SELECT MAX(trade_date) FROM market.trading_calendar
            WHERE exchange = 'SH' AND is_open AND trade_date <= ?
              AND (? IS NULL OR trade_date = ?)
            """,
            [cutoff, requested, requested],
        ).fetchone()
    if row is None or row[0] is None:
        raise ValueError("the target is not a completed trusted Shanghai session")
    return row[0]


def _review_distribution(path: Path, *, publish: bool) -> dict:
    values = load_manifest(path)
    disclosed = date.fromisoformat(values["announced_date"])
    if disclosed > datetime.now(SHANGHAI).date():
        raise ValueError("the manifest refers to a future disclosure")
    pdf = _body(SSE_HOST + values["notice_path"], byte_limit=512_000)
    issuer, peer = evidence(
        values, _sse_notices(disclosed), _eastmoney_distributions(disclosed), dividend_dates(), pdf,
    )
    if not publish:
        return {"status": "distribution_probe_passed", "review": values}

    from app.database.session import SessionLocal

    with duckdb_write_lock(timeout_seconds=10), SessionLocal() as db:
        return publish_distribution(db, issuer, peer, baseline=END)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--date", type=date.fromisoformat)
    scope.add_argument("--review-cash-distribution", type=Path)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    try:
        if args.review_cash_distribution is not None:
            result = _review_distribution(args.review_cash_distribution, publish=args.publish)
        else:
            day = _choose_day(args.date, datetime.now(SHANGHAI))
            if args.publish and day <= END:
                print(json.dumps({"status": "no_new_settled_session", "trade_date": str(day)}))
                return
            if day < END:
                raise ValueError("the daily probe starts on the frozen closing session")
            result = run(day, publish=args.publish)
    except (ValueError, OSError, duckdb.Error, SQLAlchemyError, httpx.HTTPError,
            InvalidOperation, KeyError, TypeError) as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}, ensure_ascii=False))
        raise SystemExit(2) from None
    print(json.dumps(result, default=str, ensure_ascii=False, indent=2))
    if result["status"] in {
        "probe_blocked", "retained_raw_only", "publication_blocked", "distribution_missed_ex_open",
        "distribution_conflicts_with_market", "distribution_calendar_unavailable",
        "distribution_visibility_unconfirmed",
    }:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
