"""Evidence checks for a fixed four-symbol pilot. Never publishes business data."""

import json
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from sqlalchemy.orm import Session

from app.data_sources.delist_probe import FIELDS, fetch_history, history_request
from app.repositories.raw.delist_probe import DATASET, save_probe, window_evidence

# Include the first sessions after the last transaction for status checks.
WINDOWS = {
    "002089.SZ": (date(2024, 3, 21), date(2024, 4, 19)),
    "600695.SH": (date(2022, 5, 17), date(2022, 6, 15)),
    "600555.SH": (date(2022, 6, 15), date(2022, 7, 14)),
    "603996.SH": (date(2022, 4, 26), date(2022, 5, 25)),
}
OHLC = ("open", "high", "low", "close")


def digest(content: dict) -> str:
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def verify(snapshot, batch, source: str, content: dict, count: int, *, failed=False) -> None:
    params = batch.request_params
    scope = params.get("publication_scope", params.get("research_scope"))
    if not (
        snapshot.source_name == batch.source_name == source
        and snapshot.dataset == batch.dataset
        and snapshot.batch_id == batch.id
        and batch.status == ("failed" if failed else "success")
        and batch.finished_at
        and batch.row_count == count
        and batch.accepted_count == (0 if failed else count)
        and batch.rejected_count == (count if failed else 0)
        and digest(content) == snapshot.row_hash == params["response_sha256"]
        and scope == "raw_only"
        and (snapshot.dataset == "delist_evidence" or params.get("pit_verified") is False)
        and datetime.fromisoformat(params["observed_at_utc"]).utcoffset() == timedelta(0)
    ):
        raise ValueError(f"unverified raw snapshot {snapshot.id}")


def prices(row: dict) -> tuple[Decimal, ...]:
    values = tuple(Decimal(str(row[k])) for k in OHLC)
    if not all(v.is_finite() and v > 0 for v in values):
        raise ValueError("invalid price")
    op, high, low, close = values
    if not low <= min(op, close) <= max(op, close) <= high:
        raise ValueError("invalid price range")
    return values


def positive(value) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("expected positive value")
    return result


def _trade(row: dict, *, lots: bool):
    # Tushare daily uses lots and thousands of yuan; BaoStock uses shares and yuan.
    shares = positive(row["vol"]) * 100 if lots else positive(row["volume"])
    if shares != shares.to_integral_value():
        raise ValueError("fractional shares")
    amount = positive(row["amount"]) * (1000 if lots else 1)
    return prices(row), shares, amount, positive(row["pre_close" if lots else "preclose"])


def _complete_band(row: dict) -> bool:
    try:
        return positive(row["down_limit"]) < positive(row["up_limit"])
    except (ValueError, InvalidOperation):
        return False


def records(request: dict, response: dict, *, max_rows: int = 128) -> list[dict]:
    """Validate one provider response.

    ``max_rows`` defaults to the probe contract (short 31-day windows).
    The delisted-history backfill passes a larger explicit bound for its
    year-long windows; probe callers keep the original limit unchanged.
    """
    endpoint, params = request["api_name"], request["params"]
    if "error" in response or response.get("fields") != FIELDS[endpoint].split(","):
        raise ValueError("unavailable or unexpected fields")
    if not isinstance(response.get("items"), list) or len(response["items"]) > max_rows:
        raise ValueError("invalid row count")
    rows, seen = [], set()
    for item in response["items"]:
        if not isinstance(item, list):
            raise ValueError("unexpected row")
        row = dict(zip(response["fields"], item, strict=True))
        day = row["trade_date"]
        if (
            row["ts_code"] != params["ts_code"]
            or len(day) != 8
            or not params["start_date"] <= day <= params["end_date"]
        ):
            raise ValueError("unexpected symbol or date")
        key = (date.fromisoformat(day), row.get("suspend_type"), row.get("suspend_timing"))
        if key in seen:
            raise ValueError("duplicate observation")
        seen.add(key)
        if endpoint == "daily":
            _trade(row, lots=True)
        rows.append(row)
    return rows


def capture(token: str, request: dict, *, max_rows: int = 128) -> dict:
    response = fetch_history(request, token)
    observed = datetime.now(UTC)
    error = response.get("error")
    if not error:
        try:
            records(request, response, max_rows=max_rows)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            error = "malformed_response"
    payload = {"request": request, "response": response}
    return dict(payload=payload, digest=digest(payload), observed=observed, error=error)


def persist(db: Session, captures: list[dict]) -> list[int]:
    return [save_probe(db, **item) for item in captures]


def _bao(snapshot, batch, symbol, start, end):
    data = snapshot.raw_payload
    req = data["request"]
    code = f"{symbol[-2:].lower()}.{symbol[:6]}"
    verify(snapshot, batch, "baostock", data, len(data["rows"]))
    if (
        req["code"] != code
        or req["adjustflag"] != "3"
        or req["frequency"] != "d"
        or req["endpoint"] != "query_history_k_data_plus"
        or snapshot.snapshot_date != end
        or req["fields"].split(",") != data["fields"]
        or data["error_code"] != "0"
        or any(batch.request_params.get(k) != v for k, v in req.items())
    ):
        raise ValueError("invalid BaoStock request")
    status, traded = {}, {}
    for values in data["rows"]:
        row = dict(zip(data["fields"], values, strict=True))
        day = date.fromisoformat(row["date"])
        if (
            not start <= day <= end
            or day in status
            or row["code"] != code
            or row["adjustflag"] != "3"
            or row["tradestatus"] not in ("0", "1")
        ):
            raise ValueError("invalid BaoStock observation")
        status[day] = row["tradestatus"]
        if status[day] == "1":
            traded[day] = _trade(row, lots=False)
    return traded, status


def _primary_result(primary, req, receipts):
    # Immutable content can be re-used after an intervening failure. Report the
    # requested receipt for this invocation, otherwise the newest successful content.
    matches = [(s, b) for s, b in primary if s.raw_payload.get("request") == req]
    if not matches:
        return {"status": "not_collected"}, []
    failures = [s.id for s, b in matches if b.status == "failed"]
    snapshot, batch = min(
        matches, key=lambda pair: (pair[0].id not in receipts, pair[1].status != "success")
    )
    payload = snapshot.raw_payload
    response = payload["response"]
    items = response.get("items")
    failed = batch.status == "failed"
    verify(
        snapshot,
        batch,
        "tushare",
        payload,
        len(items) if isinstance(items, list) else 0,
        failed=failed,
    )
    if any(
        batch.request_params.get(k) != v for k, v in req.items()
    ) or snapshot.snapshot_date != date.fromisoformat(req["params"]["end_date"]):
        raise ValueError("inconsistent Tushare request")
    result = {"snapshot_id": snapshot.id, "failure_ids": failures}
    if failed:
        result.update(status="failed", error=batch.error_message, code=response.get("code"))
        return result, []
    rows = records(req, response)
    result.update(status="observed" if rows else "empty", rows=len(rows))
    if req["api_name"] == "stk_limit":
        result["both_limits"] = sum(_complete_band(r) for r in rows)
    return result, rows


def compare(db: Session, receipts: tuple[int, ...] = ()) -> dict:
    primary = defaultdict(list)
    secondary = defaultdict(list)
    for snapshot, batch in window_evidence(db, WINDOWS):
        request = snapshot.raw_payload["request"]
        if snapshot.dataset == DATASET:
            primary[request["params"]["ts_code"]].append((snapshot, batch))
        else:
            secondary[request["symbol"]].append((snapshot, batch))
    pending = set(receipts)
    results = {}
    for symbol, (start, end) in WINDOWS.items():
        output = results[symbol] = {"start": start, "end": end}
        daily = {}
        for endpoint in FIELDS:
            req = history_request(endpoint, symbol, start, end)
            output[endpoint], rows = _primary_result(primary[symbol], req, receipts)
            pending.discard(output[endpoint].get("snapshot_id"))
            if endpoint == "daily":
                daily = {date.fromisoformat(r["trade_date"]): _trade(r, lots=True) for r in rows}
        output["comparison"] = {"status": "insufficient_evidence"}
        for snapshot, batch in secondary[symbol]:
            req = snapshot.raw_payload.get("request", {})
            if (
                snapshot.source_name != "baostock"
                or batch.status != "success"
                or req.get("symbol") != symbol
                or req.get("frequency") != "d"
                or req.get("start_date") != str(start)
                or req.get("end_date") != str(end)
            ):
                continue
            traded, status = _bao(snapshot, batch, symbol, start, end)
            output["baostock"] = {
                "snapshot_id": snapshot.id,
                "traded": len(traded),
                "status_counts": dict(Counter(status.values())),
                "last_observed_trade": max(traded, default=None),
            }
            if not traded or not daily:
                break
            shared = traded.keys() & daily.keys()
            output["comparison"] = {
                "status": "compared" if shared else "no_common_days",
                "common": len(shared),
                "different_ohlc": sorted(d for d in shared if traded[d][0] != daily[d][0]),
                "different_shares": sorted(d for d in shared if traded[d][1] != daily[d][1]),
                "different_pre_close": sorted(d for d in shared if traded[d][3] != daily[d][3]),
                "max_amount_delta_yuan": max(
                    (abs(traded[d][2] - daily[d][2]) for d in shared), default=None
                ),
                "bao_only": sorted(traded.keys() - daily.keys()),
                "tushare_only": sorted(daily.keys() - traded.keys()),
            }
            break
    if pending:
        raise ValueError(f"unmatched collection receipts: {sorted(pending)}")
    return results
