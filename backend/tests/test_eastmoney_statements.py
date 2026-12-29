"""Synthetic raw responses. No network, database or assumptions on historical listings."""

import json
from decimal import Decimal as D, localcontext
from hashlib import sha256

import pytest

from app.data_sources import eastmoney, eastmoney_statements as statements


def _row(report="BALANCE", code="600001", **changes):
    row = dict(
        SECUCODE=code+(".SH" if code.startswith("6") else ".SZ"), SECURITY_CODE=code,
        ORG_CODE="10004712", SECURITY_TYPE_CODE="058001001", DATE_TYPE_CODE="001",
        REPORT_TYPE_CODE="001", DATA_STATE="2", NOTICE_DATE="2018-03-15 00:00:00",
        REPORT_DATE="2016-12-31 00:00:00",
    )
    row.update(dict.fromkeys(statements.NUMERIC[report], None))
    row.update(changes)
    return row


def _response(*rows, pages=1, count=None, version="first"):
    metadata = dict(data=rows, pages=pages, count=len(rows) if count is None else count)
    return json.dumps(dict(success=True, code=0, result=metadata, version=version))


@pytest.mark.parametrize("report", statements.REPORTS)
@pytest.mark.parametrize("exchange", statements.EXCHANGES)
def test_raw_body_parameters_and_no_contemporary_tags(report, exchange, monkeypatch):
    params = statements.request_params(report, 2025, exchange, 2)
    assert params["reportName"] == "RPT_DMSK_FN_"+report
    assert params["columns"].split(",") == list(statements.COLUMNS[report])
    assert params["pageSize"] == 500 and params["pageNumber"] == 2
    assert (params["sortColumns"], params["sortTypes"]) == ("SECURITY_CODE,SECUCODE", "1,1")
    assert '(SECURITY_TYPE_CODE="058001001")' in params["filter"]
    assert "(REPORT_DATE='2025-12-31')" in params["filter"]
    low, high = ("600000", "605999") if exchange == "SH" else ("000001", "004999")
    assert f'(SECURITY_CODE>="{low}")(SECURITY_CODE<="{high}")' in params["filter"]
    assert all(k not in str(params) for k in ("INDUSTRY", "NAME_ABBR", "MARKET", "UPDATE_DATE"))
    raw = '  {"success":false,"message":"不支持字段"}\r\n'

    def get(self, host, path, sent, *, max_bytes):
        assert (host, path) == ("https://datacenter-web.eastmoney.com", "/api/data/v1/get")
        assert params == sent and max_bytes == 2_000_000
        return {}, raw

    monkeypatch.setattr(eastmoney.EastmoneyDataSource, "_get_json_with_raw", get)
    assert statements.fetch(report, 2025, exchange, 2) == raw


@pytest.mark.parametrize("args", [
    ("INCOME", 2015, "SH", 1), ("CASHFLOW", 2026, "SZ", 1), ("BALANCE", 2016.0, "SH", 1),
    ("INCOME", 2021, "BJ", 1), ("CONSOLIDATED", 2020, "SH", 1), ("INCOME", 2020, "SZ", 0),
    ("BALANCE", 2016, "SH", True), ("BALANCE", 2016, "SH", 13),
])
def test_invalid_request_is_rejected_before_transport(args, monkeypatch):
    monkeypatch.setattr(eastmoney, "EastmoneyDataSource", lambda: pytest.fail("no request"))
    with pytest.raises(ValueError):
        statements.fetch(*args)


def test_preserve_later_notice_issuer_and_exact_values_without_market_labels():
    item = _row(
        "INCOME", "000001", TOTAL_PROFIT="VALUE", INCOME_TAX="1.25e-2",
        PARENT_NETPROFIT=3000000000, SECURITY_NAME_ABBR="current", INDUSTRY_CODE="today",
    )
    raw = _response(item).replace('"VALUE"', "12345678901234567890.123456789")
    with localcontext(prec=5):
        pages, count, (row,) = statements.parse(raw, "INCOME", 2016, "SZ", 1)
        checks = statements.residuals("INCOME", row)
    assert pages == count == 1
    assert row["NOTICE_DATE"] == "2018-03-15 00:00:00"
    assert row["REPORT_DATE"] == "2016-12-31 00:00:00"
    assert row["DATA_STATE"] == "2" and row["ORG_CODE"] == "10004712"
    assert set(row) == set(statements.COLUMNS["INCOME"])
    assert row["TOTAL_PROFIT"] == D("12345678901234567890.123456789")
    assert row["INCOME_TAX"] == D("0.0125") and isinstance(row["PARENT_NETPROFIT"], D)
    assert row["OPERATE_INCOME"] is None
    assert checks == {"net_profit_derived": D("12345678901234567890.110956789")}
    assert "net_profit_derived" not in row and "NETPROFIT" not in row


def test_residuals_keep_sign_and_never_replace_missing_amounts():
    balance = _row(TOTAL_ASSETS="100.20", TOTAL_LIABILITIES="58.01", TOTAL_EQUITY=42)
    assert statements.residuals("BALANCE", balance) == {"balance_residual": D("0.19")}
    income = _row("INCOME", TOTAL_PROFIT=99, PARENT_NETPROFIT=70, INCOME_TAX=None)
    assert statements.residuals("INCOME", income) == {"net_profit_derived": None}
    cash = _row(
        "CASHFLOW", NETCASH_OPERATE="10.2", NETCASH_INVEST="-8.0", NETCASH_FINANCE="-12.2",
        CCE_ADD="-10.3", BEGIN_CCE=90, END_CCE="79.7",
    )
    result = statements.parse(_response(cash), "CASHFLOW", 2016, "SH", 1)[2][0]
    assert statements.residuals("CASHFLOW", result) == {
        "fx_residual": D("-0.3"), "cash_change_residual": D(0),
    }
    result.update(NETCASH_INVEST=None, BEGIN_CCE=None)
    assert statements.residuals("CASHFLOW", result) == {
        "fx_residual": None, "cash_change_residual": None,
    }


@pytest.mark.parametrize(("code", "exchange"), [
    ("688001", "SH"), ("300001", "SZ"), ("001001", "SZ"), ("001199", "SZ"),
    ("900901", "SH"), ("430001", "SZ"), ("920001", "SZ"), ("600001", "SZ"),
    ("000001", "SH"), ("000000", "SZ"), ("604001", "SH"),
])
def test_wrong_board_receipt_or_exchange_is_rejected(code, exchange):
    with pytest.raises(ValueError, match="security"):
        statements.parse(_response(_row(code=code)), "BALANCE", 2016, exchange, 1)


@pytest.mark.parametrize("change", [
    dict(REPORT_DATE="2016-09-30"), dict(REPORT_DATE="2017-12-31"),
    dict(DATE_TYPE_CODE="002"), dict(REPORT_TYPE_CODE="003"), dict(SECURITY_TYPE_CODE="B"),
    dict(NOTICE_DATE="2016-01-01"), dict(NOTICE_DATE="2017-02-30"), dict(NOTICE_DATE=None),
    dict(DATA_STATE=""), dict(ORG_CODE=True), dict(SECURITY_CODE=600001),
    dict(SECUCODE="600002.SH"), dict(TOTAL_ASSETS="NaN"), dict(TOTAL_EQUITY=True),
    dict(TOTAL_LIABILITIES="1,000"), dict(TOTAL_EQUITY=""),
])
def test_reject_changed_period_bad_date_or_invalid_number(change):
    with pytest.raises(ValueError):
        statements.parse(_response(_row(**change)), "BALANCE", 2016, "SH", 1)


def test_reject_supplier_failures_duplicate_keys_and_wrong_statement():
    raw = _response(_row(TOTAL_EQUITY=123))
    partial = _row()
    del partial["MONETARYFUNDS"]
    for bad in (
        raw.replace('"code": 0', '"code": 9501'), raw.replace("true", "false"),
        raw.replace('"code": 0', '"code": 6, "code": 0'), raw.replace("123", "NaN"),
        raw.replace("123", "Infinity"), _response(partial), _response(_row("INCOME")),
        _response(), _response(_row(), count=True), _response(_row(), pages=2),
        _response(_row(), count=2), _response(_row(), _row()), None,
    ):
        with pytest.raises(ValueError):
            statements.parse(bad, "BALANCE", 2016, "SH", 1)


def test_check_exact_page_boundaries_and_stable_sha_audit(monkeypatch):
    monkeypatch.setattr(statements, "PAGE_SIZE", 2)
    first, second, third = (
        _row(code="600001", TOTAL_EQUITY="11"),
        _row(code="600002", NOTICE_DATE="2017-03-01"),
        _row(code="600003", DATA_STATE="1"),
    )
    page1 = _response(first, second, count=3, pages=2)
    page2 = _response(third, count=3, pages=2, version="second")
    args = "BALANCE", 2016, "SH"
    rows = statements.parse_year([page1, page2], *args)
    assert [row["SECURITY_CODE"] for row in rows] == ["600001", "600002", "600003"]
    proof = statements.evidence([page1, page2], *args)
    assert proof["pages"] == 2 and proof["count"] == 3 and not proof["pit_verified"]
    assert proof["states"] == {"1": 1, "2": 2} and proof["missing"]["TOTAL_EQUITY"] == 2
    assert (proof["notice_min"], proof["notice_max"]) == ("2017-03-01", "2018-03-15")
    assert proof["page_versions"] == ["first", "second"]
    assert proof["page_sha256"] == [sha256(p.encode()).hexdigest() for p in (page1, page2)]
    reencoded = statements.evidence([page1+" ", page2], *args)
    assert reencoded["rows_sha256"] == proof["rows_sha256"]
    assert reencoded["page_sha256"] != proof["page_sha256"]
    revised = statements.evidence([page1.replace('"11"', '"12"'), page2], *args)
    assert revised["keys_sha256"] == proof["keys_sha256"]
    assert revised["rows_sha256"] != proof["rows_sha256"]
    assert revised["requests_sha256"] == proof["requests_sha256"]
    for bad in (
        [], [page1], [page2, page1], [page1, page2, page2], [page1, page1],
        [page1, _response(second, count=3, pages=2)],
        [page1, _response(third, _row(code="600004"), count=4, pages=2)],
        [_response(second, first, count=3, pages=2), page2],
    ):
        with pytest.raises(ValueError):
            statements.parse_year(bad, *args)
        with pytest.raises(ValueError):
            statements.evidence(bad, *args)
