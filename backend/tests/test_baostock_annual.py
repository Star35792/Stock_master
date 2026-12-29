"""Offline SDK-shaped objects with non-numeric missing cells and exact source strings."""

import json
from decimal import Decimal as D, localcontext
from types import SimpleNamespace

import pytest

from app.data_sources import baostock_annual as bao

SYMBOL = "000961.SZ"
YEAR = 2022
PROFIT = [
    "sz.000961", "2023-04-25", "2022-12-31", "-0.484699", "-0.163118", "-0.000899",
    "-9629890538.150000", "-2.396570", "59036308075.820000", "3826558901.00", "3811022817.00",
]


def result(kind="profit", *, symbol=SYMBOL, year=YEAR, **updates):
    cells = dict.fromkeys(bao.FIELDS[kind], "")
    cells.update(code=bao.code(symbol), pubDate=f"{year+1}-04-25", statDate=f"{year}-12-31")
    cells.update(updates)
    return SimpleNamespace(fields=list(cells), data=[list(cells.values())], error_code="0")


def parsed(kind, *, symbol=SYMBOL, year=YEAR, **updates):
    response = result(kind, symbol=symbol, year=year, **updates)
    raw = bao.capture(response, symbol, year, kind)
    return bao.parse(raw, symbol, year, kind)


def test_wire_profit_order_and_preserved_precision():
    sdk = result()
    sdk.data = [PROFIT.copy()]
    raw = bao.capture(sdk, SYMBOL, YEAR, "profit")
    assert json.loads(raw) == {"fields": [
        "code", "pubDate", "statDate", "roeAvg", "npMargin", "gpMargin", "netProfit",
        "epsTTM", "MBRevenue", "totalShare", "liqaShare",
    ], "data": [PROFIT]}
    with localcontext(prec=4):
        row = bao.parse(raw, SYMBOL, YEAR, "profit")
    assert str(row.values["netProfit"]) == "-9629890538.150000"
    assert str(row.values["MBRevenue"]) == "59036308075.820000"
    assert row.values["epsTTM"] == D("-2.396570")
    assert row.pub_date.isoformat() == "2023-04-25"
    assert row.stat_date.isoformat() == "2022-12-31"
    row.values.clear()
    assert row.values["totalShare"] == D("3826558901.00")
    assert sdk.data == [PROFIT]


@pytest.mark.parametrize("kind", bao.KINDS)
def test_no_record_null_cells_and_measured_zero_are_distinct(kind):
    sdk = result(kind)
    sdk.data.clear()
    args = SYMBOL, YEAR, kind
    assert bao.parse(bao.capture(sdk, *args), *args) is None
    row = parsed(kind, symbol="600338.SH", year=2023)
    assert bao.code(row.symbol) == "sh.600338"
    assert set(row.values.values()) == {None}
    metric = bao.FIELDS[kind][-1]
    assert parsed(kind, **{metric: "0.000000"}).values[metric] == 0


@pytest.mark.parametrize("bad", [
    "code", "absent_code", "currency", "fields", "shape", "two", "value", "giant",
])
def test_bad_sdk_response_fails_before_capture(bad):
    sdk = result()
    if bad == "code":
        sdk.error_code = "10001006"
        sdk.error_msg = "private token"
    elif bad == "absent_code":
        del sdk.error_code
    elif bad == "currency":
        sdk.currency = "USD"
    elif bad == "fields":
        sdk.fields.reverse()
    elif bad == "shape":
        sdk.data[0].pop()
    elif bad == "two":
        sdk.data.append(sdk.data[0])
    elif bad == "value":
        sdk.data[0][-1] = 0.123
    else:
        sdk.data[0][-1] = "1"*bao.MAX_BYTES
    with pytest.raises(ValueError) as exc:
        bao.capture(sdk, SYMBOL, YEAR, "profit")
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("changes", [
    dict(code="sh.000961"), dict(code="sz.000962"), dict(statDate="2022-09-30"),
    dict(statDate="2023-12-31"), dict(pubDate="2022-12-31"), dict(pubDate=""),
    dict(pubDate="20230425"), dict(pubDate="2023-02-29"), dict(netProfit="NaN"),
    dict(netProfit="1,230"), dict(netProfit=" null"), dict(netProfit="Infinity"),
    dict(netProfit="1e9999"), dict(netProfit="1e-20"),
])
def test_invalid_annual_observation_is_not_silently_removed(changes):
    with pytest.raises(ValueError):
        parsed("profit", **changes)


@pytest.mark.parametrize(("symbol", "year", "kind"), [
    ("300001.SZ", YEAR, "profit"), ("688001.SH", YEAR, "profit"),
    ("000961.SH", YEAR, "cash"), ("920001.BJ", YEAR, "balance"),
    (SYMBOL, YEAR, "income"), (SYMBOL, 2015, "profit"), (SYMBOL, 2023.0, "cash"),
])
def test_invalid_scope(symbol, year, kind):
    with pytest.raises(ValueError):
        bao.capture(result(), symbol, year, kind)


def test_stored_envelope_must_match_sdk_string_matrix_without_extra_keys():
    raw = bao.capture(result("cash", CFOToNP="-0.7"), SYMBOL, YEAR, "cash")
    for bad in (
        raw.replace('"data":', '"data":[],"data":'), raw.replace('"-0.7"', "-0.7"),
        raw.replace('"fields":', '"extra":0,"fields":'), raw.replace("CFOToNP", "CFOToOR"),
        "[]", "{}", "null",
    ):
        with pytest.raises(ValueError):
            bao.parse(bad, SYMBOL, YEAR, "cash")
