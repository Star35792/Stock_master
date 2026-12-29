"""Latest Eastmoney distribution history for checks only, never first-public terms."""

import json
import re
from decimal import Decimal

from app.data_sources import eastmoney, eastmoney_annual as em

REPORT = "RPT_SHAREBONUS_DET"
LIMIT = 500


def params(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r"00[0-9]{4}\.SZ|60[0-9]{4}\.SH", symbol):
        raise ValueError("not an A-share main board code")
    return {
        "reportName": REPORT, "columns": "ALL", "pageNumber": 1, "pageSize": LIMIT,
        "sortTypes": "-1", "sortColumns": "REPORT_DATE", "source": "WEB", "client": "WEB",
        "filter": f'(SECURITY_CODE="{symbol[:6]}")',
    }


def fetch(symbol):
    _, raw = eastmoney.EastmoneyDataSource()._get_json_with_raw(
        em.HOST, em.PATH, params(symbol), max_bytes=500_000,
    )
    return raw


def envelope(symbol, raw):
    params(symbol)
    if not isinstance(raw, str) or not 0 < len(raw.encode()) <= 500_000:
        raise ValueError("invalid cash plan size")
    payload = json.loads(
        raw, object_pairs_hook=em._unique, parse_float=Decimal, parse_constant=em._invalid_constant,
    )
    if (
        not isinstance(payload, dict) or payload.get("success") is not True
        or type(payload.get("code")) is not int or payload["code"] != 0
        or not isinstance(payload.get("result"), dict)
    ):
        raise ValueError("invalid cash plan envelope")
    box = payload["result"]
    data = box.get("data")
    if (
        not isinstance(data, list) or not 0 < len(data) <= LIMIT
        or type(box.get("pages")) is not int or box["pages"] != 1
        or type(box.get("count")) is not int or box["count"] != len(data)
    ):
        raise ValueError("incomplete cash plan history")
    for row in data:
        if (
            not isinstance(row, dict) or row.get("SECURITY_CODE") != symbol[:6]
            or row.get("SECUCODE", symbol) != symbol
            or not isinstance(row.get("REPORT_DATE"), str)
        ):
            raise ValueError("foreign cash plan row")
    return data
