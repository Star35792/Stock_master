"""Bounded Tushare history requests. The token never enters the evidence payload."""

import json
import re
from datetime import date
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

FIELDS = {
    "daily": "ts_code,trade_date,open,high,low,close,pre_close,vol,amount",
    "stk_limit": "ts_code,trade_date,pre_close,up_limit,down_limit",
    "stock_st": "ts_code,trade_date,name,type,type_name",
    "suspend_d": "ts_code,trade_date,suspend_type,suspend_timing",
}
MAX_BYTES = 64_000


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def history_request(endpoint: str, symbol: str, start: date, end: date) -> dict:
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", symbol) or not 0 <= (end - start).days <= 30:
        raise ValueError("expected one SH/SZ stock over at most 31 calendar days")
    return {
        "api_name": endpoint,
        "params": {
            "ts_code": symbol,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
        },
        "fields": FIELDS[endpoint],
    }


def fetch_history(request: dict, token: str) -> dict:
    if not token:
        raise ValueError("TUSHARE_TOKEN is not configured")
    req = Request(
        "https://api.tushare.pro",
        data=json.dumps({**request, "token": token}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with build_opener(_NoRedirect()).open(req, timeout=12) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"error": "response_too_large"}
        # Preserve decimal text. Provider messages may include credentials.
        data = json.loads(raw, parse_float=str)
        if data["code"] != 0:
            code = data["code"]
            return {"error": "provider_rejected", "code": code if type(code) is int else None}
        result = data["data"]
        payload = {"fields": result["fields"], "items": result["items"]}
        if token in json.dumps(payload, ensure_ascii=False):
            return {"error": "credential_in_response"}
        return payload
    except (HTTPException, OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        return {"error": type(exc).__name__}
