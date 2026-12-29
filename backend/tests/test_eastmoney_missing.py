"""Synthetic F10 annual projection contract, independent of network and local storage."""

import json
from decimal import Decimal

import pytest

from app.data_sources import eastmoney, eastmoney_missing as f10

SYMBOL = "000961.SZ"
YEARS = (2023, 2022)


def record(kind="income", symbol=SYMBOL, year=2023, org="通用", **overrides):
    data = dict(
        SECUCODE=symbol, SECURITY_CODE=symbol[:6], SECURITY_TYPE_CODE="058001001",
        ORG_CODE="10005817", ORG_TYPE=org, CURRENCY="CNY", REPORT_TYPE="年报",
        REPORT_DATE=f"{year}-12-31 00:00:00", NOTICE_DATE=f"{year+1}-04-23 00:00:00",
        UPDATE_DATE=f"{year+2}-04-30 00:00:00", SECURITY_NAME_ABBR="current",
    )
    data.update(dict.fromkeys(f10.NUMERIC[kind], "88.15"))
    data.update(overrides)
    return data


def envelope(*rows, **changes):
    return json.dumps({**dict(pages=1, count=len(rows), data=rows), **changes})


@pytest.mark.parametrize(("kind", "endpoint"), [
    ("balance", "zcfzb"), ("income", "lrb"), ("cash_flow", "xjllb"),
])
def test_fetch_preserves_bounded_original_and_explicit_dates(kind, endpoint, monkeypatch):
    body = " " + envelope(record(kind), record(kind, year=2022)) + "\r\n"

    def get(self, host, path, params, *, max_bytes):
        assert host == "https://emweb.securities.eastmoney.com"
        assert path == f"/PC_HSF10/NewFinanceAnalysis/{endpoint}AjaxNew"
        assert max_bytes == 2_000_000 and self.retries == 0
        assert params == dict(
            companyType=4, reportDateType=1, reportType=1,
            dates="2023-12-31,2022-12-31", code="SZ000961",
        )
        return {}, body

    monkeypatch.setattr(eastmoney.EastmoneyDataSource, "_get_json_with_raw", get)
    assert f10.fetch(kind, SYMBOL, YEARS) == body
    rows = f10.parse(body, kind, SYMBOL, YEARS)
    assert len(rows) == len(json.loads(body)["data"]) == 2
    assert rows[0]["NOTICE_DATE"] == "2024-04-23 00:00:00"
    assert rows[0]["UPDATE_DATE"] == "2025-04-30 00:00:00"
    assert "SECURITY_NAME_ABBR" not in rows[0]


@pytest.mark.parametrize(("symbol", "years", "ctype"), [
    ("600001.SZ", YEARS, 4), ("300001.SZ", YEARS, 4), ("688001.SH", YEARS, 4),
    ("920001.BJ", YEARS, 4), ("001020.SZ", YEARS, 4), ("600001.sh", YEARS, 4),
    (SYMBOL, [2023], 4), (SYMBOL, (2023.0,), 4), (SYMBOL, (2020, 2021), 4),
    (SYMBOL, (2023, 2023), 4), (SYMBOL, (2025, 2024, 2023, 2022, 2021, 2020), 4),
    (SYMBOL, (2026,), 4), (SYMBOL, (), 4), (SYMBOL, YEARS, True), (SYMBOL, YEARS, 5),
])
def test_bad_arguments_rejected_before_transport(symbol, years, ctype, monkeypatch):
    monkeypatch.setattr(eastmoney, "EastmoneyDataSource", lambda **_: pytest.fail("no HTTP"))
    with pytest.raises(ValueError):
        f10.fetch("income", symbol, years, company_type=ctype)


@pytest.mark.parametrize(("org", "ctype"), [("银行", 3), ("保险", 2), ("证券", 1), ("通用", 4)])
def test_common_income_routes_annual_financial_layout(org, ctype):
    income, = f10.parse(envelope(record(org=org)), "income", SYMBOL, YEARS)
    assert f10.COMPANY_TYPES[income["ORG_TYPE"]] == ctype
    for kind in f10.KINDS:
        item = record(kind, org=org)
        if kind == "balance" and org == "银行":
            del item["MONETARYFUNDS"]
        if kind == "income" and org != "通用":
            del item["TOTAL_OPERATE_INCOME"]
        row, = f10.parse(envelope(item), kind, SYMBOL, YEARS, company_type=ctype)
        assert row["ORG_TYPE"] == org and set(row) >= set(f10.NUMERIC[kind])
        if kind == "balance" and org != "通用":
            with pytest.raises(ValueError):
                f10.parse(envelope(item), kind, SYMBOL, YEARS)


def test_missing_years_and_null_revision_stay_missing_with_precise_amounts():
    item = record(year=2022, UPDATE_DATE=None, NETPROFIT="TOKEN", PARENT_NETPROFIT=None)
    raw = envelope(item).replace('"TOKEN"', "-1234567890123456.7890123")
    row, = f10.parse(raw, "income", SYMBOL, YEARS)
    assert row["REPORT_DATE"].startswith("2022") and row["UPDATE_DATE"] is None
    assert row["NETPROFIT"] == Decimal("-1234567890123456.7890123")
    assert row["PARENT_NETPROFIT"] is None
    assert f10.parse(json.dumps(f10._EMPTY), "income", SYMBOL, YEARS) == ()
    assert f10.parse(envelope(), "income", SYMBOL, YEARS) == ()


@pytest.mark.parametrize("changes", [
    dict(REPORT_TYPE="三季报"), dict(REPORT_DATE="2023-09-30"), dict(NOTICE_DATE=None),
    dict(UPDATE_DATE="2024-02-31"), dict(CURRENCY="USD"), dict(ORG_TYPE="未知"),
    dict(SECUCODE="000962.SZ"), dict(SECURITY_CODE="000962"), dict(ORG_CODE=None),
    dict(SECURITY_TYPE_CODE="other"), dict(NETPROFIT="NaN"), dict(BASIC_EPS=True),
])
def test_invalid_identity_or_metric_is_rejected(changes):
    with pytest.raises(ValueError):
        f10.parse(envelope(record(**changes)), "income", SYMBOL, YEARS)


def test_no_hidden_partial_invalid_or_duplicated_response():
    row = record()
    for bad in (
        "{}", '{"$type":"1","$types":{}}', envelope(row, pages=2), envelope(row, count=0),
        envelope(row, success=False), envelope(row, count=True), envelope(row, row),
        envelope(record(year=2022), row), envelope(row, record(year=2022, ORG_CODE="100")),
        envelope(record(year=2021)), envelope(record(kind="cash_flow")),
        envelope(row).replace('"count": 1', '"count": 1,"count": 1'),
        envelope(row).replace('"88.15"', "Infinity"), "界"*666667,
    ):
        with pytest.raises(ValueError):
            f10.parse(bad, "income", SYMBOL, YEARS)
