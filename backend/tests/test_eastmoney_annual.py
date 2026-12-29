"""Offline annual report contracts, including failures at supplier page boundaries."""

import json
from contextlib import nullcontext
from decimal import Decimal as D
from http.client import IncompleteRead
from io import BytesIO

import pytest

from app.data_sources import eastmoney, eastmoney_annual as annual


def test_truncated_response_and_byte_budget(monkeypatch):
    client = eastmoney.EastmoneyDataSource(retries=0)
    args = ("https://example.invalid", "/api/data/v1/get", {})

    class Dropped:
        def read(self, size):
            assert size == 101
            raise IncompleteRead(b"unaligned", 120)

    monkeypatch.setattr(eastmoney, "urlopen", lambda *a, **kw: nullcontext(Dropped()))
    with pytest.raises(eastmoney.EastmoneyDataError) as e:
        client._get_json_with_raw(*args, max_bytes=100)
    assert isinstance(e.value.__cause__, IncompleteRead)
    monkeypatch.setattr(eastmoney, "urlopen", lambda *a, **kw: BytesIO(b"{}"))
    with pytest.raises(ValueError, match="exceeds"):
        client._get_json_with_raw(*args, max_bytes=1)
    with pytest.raises(ValueError, match="byte bound"):
        client._get_json_with_raw(*args, max_bytes=True)
    assert client._get_json_with_raw(*args, max_bytes=2) == ({}, "{}")
    assert client._get_json_with_raw(*args) == ({}, "{}")


def _row(symbol="000001.SZ", **changes):
    row = dict(
        SECUCODE=symbol, SECURITY_CODE=symbol[:6], SECURITY_TYPE_CODE="058001001",
        ORG_CODE="0010004085", REPORTDATE="2024-12-31 00:00:00",
        NOTICE_DATE="2025-03-15 00:00:00", EITIME="2025-03-14 19:37:21",
        UPDATE_DATE="2026-03-21 00:00:00", BASIC_EPS="2.15", DEDUCT_BASIC_EPS=None,
        TOTAL_OPERATE_INCOME=146695000000, PARENT_NETPROFIT=-730000000,
        WEIGHTAVG_ROE="10.08", BPS="21.89", MGJYXJJE=0,
    )
    return {**row, **changes}


def _response(rows, **metadata):
    result = dict(data=rows, pages=1, count=len(rows))
    return json.dumps(dict(success=True, code=0, result={**result, **metadata}))


def test_request_filters_annual_a_shares_and_preserves_the_original_text(monkeypatch):
    expected = annual.request_params(2024, 3)
    assert expected["reportName"] == "RPT_LICO_FN_CPD"
    assert expected["filter"] == (
        """(SECURITY_TYPE_CODE="058001001")(REPORTDATE='2024-12-31')"""
        '(TRADE_MARKET_CODE!="069001017")'
    )
    assert expected["sortColumns"] == "SECURITY_CODE,SECUCODE"
    assert expected["sortTypes"] == "1,1"
    assert expected["pageSize"] == 500 and expected["pageNumber"] == 3
    assert set(expected["columns"].split(",")) == set(_row())
    body = ' { "success":false, "message":"源数据不可用" }\r\n'

    def get(self, host, path, params, *, max_bytes):
        assert max_bytes == 2_000_000
        assert host == eastmoney.VALUATION_HISTORY_HOST
        assert path == "/api/data/v1/get" and expected == params
        return {"irrelevant": True}, body

    monkeypatch.setattr(eastmoney.EastmoneyDataSource, "_get_json_with_raw", get)
    assert annual.fetch(2024, 3) == body
    with pytest.raises(ValueError):
        annual.parse(body, 2024, 3)


@pytest.mark.parametrize(("year", "page"), [
    (2015, 1), (2026, 1), (True, 1), ("2024", 1), (2024, False), (2024, 0), (2024, 1.0),
    (2024, 21),
])
def test_invalid_year_and_page_are_rejected_before_transport(year, page):
    with pytest.raises(ValueError):
        annual.request_params(year, page)
    with pytest.raises(ValueError):
        annual.parse("{}", year, page)


def test_keeps_original_timestamps_and_exact_amounts_without_current_industry():
    rows = [_row(s) for s in ("000001.SZ", "300001.SZ", "600001.SH", "688001.SH")]
    rows[0].update(BOARD_NAME="现行行业", PUBLISHNAME="当前板块", SECURITY_NAME_ABBR="当下简称")
    raw = _response(rows).replace('"21.89"', "21.890000000000000000001")
    pages, count, data = annual.parse(raw, 2024, 1)
    assert pages == 1 and count == 4 and isinstance(data, tuple)
    assert annual.parse_year([raw], 2024) == data
    assert [r["SECUCODE"] for r in data] == [r["SECUCODE"] for r in rows]
    first = data[0]
    assert set(first) == set(_row())
    assert first["ORG_CODE"] == "0010004085"
    assert first["BPS"] == D("21.890000000000000000001")
    assert first["DEDUCT_BASIC_EPS"] is None
    assert first["WEIGHTAVG_ROE"] == D("10.08")
    assert first["PARENT_NETPROFIT"] == D("-730000000")
    assert first["MGJYXJJE"] == D("0")
    assert all(isinstance(first[k], D) or first[k] is None for k in annual.NUMERIC)
    for k in ("NOTICE_DATE", "UPDATE_DATE", "EITIME", "REPORTDATE"):
        assert first[k] == rows[0][k]


@pytest.mark.parametrize("symbol", [
    "000001.SH", "600001.SZ", "920001.BJ", "830000.BJ", "430001.OC", "200001.SZ",
    "900001.SH", "510300.SH", "00000X.SZ", "00000１.SZ", "688001.HK",
])
def test_other_markets_security_classes_and_wrong_exchanges_are_rejected(symbol):
    with pytest.raises(ValueError, match="security"):
        annual.parse(_response([_row(symbol)]), 2024, 1)


@pytest.mark.parametrize("change", [
    dict(SECURITY_CODE="000002"), dict(SECURITY_TYPE_CODE="058001008"), dict(ORG_CODE=None),
    dict(REPORTDATE="2024-09-30"), dict(REPORTDATE="2023-12-31"), dict(UPDATE_DATE="2025-02-29"),
    dict(NOTICE_DATE="2024-02-09"), dict(EITIME=None), dict(EITIME="2025-03-15 24:00:01"),
    dict(BASIC_EPS=True), dict(BPS="1,012"), dict(PARENT_NETPROFIT="-"),
    dict(DEDUCT_BASIC_EPS="NaN"), dict(TOTAL_OPERATE_INCOME="Infinity"), dict(WEIGHTAVG_ROE="4%"),
])
def test_bad_period_date_identity_or_amount_cannot_silently_become_missing(change):
    with pytest.raises(ValueError):
        annual.parse(_response([_row(**change)]), 2024, 1)


def test_duplicate_columns_constants_incomplete_rows_and_supplier_errors():
    missing = _row()
    del missing["MGJYXJJE"]
    intact = _response([_row()])
    for raw in (
        _response([missing]), _response([None]), intact.replace('"2.15"', "NaN"),
        intact.replace('"2.15"', '1,"BASIC_EPS":2'), intact.replace('"code": 0', '"code": 9501'),
        "[]", "not json", _response([]), _response([_row()], count=True),
        _response([_row()], pages=True), _response([_row()], count=500), _response([_row()]*2),
        _response([_row("688001.SH"), _row("300001.SZ")]),
    ):
        with pytest.raises(ValueError):
            annual.parse(raw, 2024, 1)


def test_whole_year_checks_count_completeness_and_unique_order_across_pages(monkeypatch):
    monkeypatch.setattr(annual, "PAGE_SIZE", 2)
    a, b, c, d = (_row(f"00000{i}.SZ") for i in range(1, 5))
    first = _response([a, b], count=3, pages=2)
    last = _response([c], count=3, pages=2)
    assert annual.parse(last, 2024, 2)[:2] == (2, 3)
    assert [r["SECUCODE"] for r in annual.parse_year([first, last], 2024)] == [
        "000001.SZ", "000002.SZ", "000003.SZ",
    ]
    for raw_pages in (
        [], [first], [first, last, last], [last, first], [first, first],
        [first, _response([b], count=3, pages=2)], [first, _response([a], count=3, pages=2)],
        [first, _response([c, d], count=4, pages=2)], [first, _response([d], count=3, pages=3)],
    ):
        with pytest.raises(ValueError):
            annual.parse_year(raw_pages, 2024)
    with pytest.raises(ValueError):
        annual.parse(last, 2024, 3)
