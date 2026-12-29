"""HiThink annual batch wire contract. No live account, filesystem or network."""

import json
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from app.data_sources import hithink_statement_batch as batch

SYMBOLS = ("600519.SH", "000858.SZ", "430047.BJ")
END = 1640880000000
KEY = "test-token-not-a-real-key"


def _row(**changes):
    row = dict(
        thscode=SYMBOLS[0], ticker="600519", period="annual", fiscal_year=2021,
        fiscal_period="FY", report_date_ms=1680192000000, period_end_ms=END,
        currency="CNY", operating_income=90123456789012345, net_profit=None,
    )
    return {**row, **changes}


def _group(**changes):
    return {**dict(thscode=SYMBOLS[0], timestamp=END, item=[_row()]), **changes}


def _raw(*groups):
    return json.dumps(dict(code=0, message="success", request_id="trace", data=dict(item=groups)))


def _parse(raw, kind="income"):
    return batch.parse(raw, kind, SYMBOLS, 2017, 2021)


def test_exact_wire_values_delayed_report_explicit_null_empty_and_omitted():
    prior = _row(fiscal_year=2020, period_end_ms=1609344000000, report_date_ms=1609344000000)
    raw = _raw(
        _group(item=[_row(basic_eps="fraction"), prior]),
        _group(thscode=SYMBOLS[2], timestamp=None, item=[]),
    ).replace('"fraction"', "68.50123456789123456789")
    result = _parse(raw)
    assert list(result) == [SYMBOLS[0], SYMBOLS[2]] and result[SYMBOLS[2]] == ()
    row, old = result[SYMBOLS[0]]
    assert row["basic_eps"] == batch.Decimal("68.50123456789123456789")
    assert row["operating_income"] == batch.Decimal(90123456789012345)
    assert isinstance(row["operating_income"], batch.Decimal) and row["net_profit"] is None
    assert old == prior
    assert type(row["fiscal_year"]) is int and row["report_date_ms"] == 1680192000000


@pytest.mark.parametrize(("kind", "metric"), [
    ("income", "parent_holder_net_profit"), ("balance", "holder_equity_total"),
    ("cash_flow", "act_cash_flow_net"),
])
def test_native_statement_kinds_do_not_cross(kind, metric):
    row = {k: v for k, v in _row().items() if k not in {"net_profit", "operating_income"}}
    row[metric] = -412
    raw = _raw(_group(item=[row]))
    assert _parse(raw, kind)[SYMBOLS[0]][0][metric] == -412
    with pytest.raises(batch.BatchError, match="invalid_fields"):
        _parse(raw, "cash_flow" if kind != "cash_flow" else "balance")


@pytest.mark.parametrize("changes", [
    {"thscode": SYMBOLS[1]}, {"ticker": "000858"}, {"period": "quarterly"},
    {"fiscal_period": "Q4"}, {"fiscal_year": 2022}, {"fiscal_year": True},
    {"fiscal_year": 2016}, {"currency": "USD"}, {"period_end_ms": END+1},
    {"report_date_ms": END-1}, {"report_date_ms": None}, {"report_date_ms": END*1000},
    {"basic_eps": True}, {"basic_eps": "2.10"}, {"operating_income": {}},
    {"operating_income": float("inf")}, {"net_profit": float("nan")},
    {"assets_total": 1}, {"unknown_field": 2},
])
def test_untrusted_statement_rows_fail_closed(changes):
    with pytest.raises(batch.BatchError):
        _parse(_raw(_group(item=[_row(**changes)])))


@pytest.mark.parametrize("groups", [
    [], [_group(timestamp=None)], [_group(timestamp=1680192000000)], [_group(item=[])],
    [_group(item=[_row(), _row()])], [_group(), _group()],
    [_group(thscode="000001.SZ", item=[], timestamp=None)],
    [_group(thscode=SYMBOLS[2], item=[], timestamp=None), _group()],
    [_group(item=[_row(fiscal_year=2020, period_end_ms=1609344000000), _row()])],
    [_group(item=None)], [dict(item=[], thscode=SYMBOLS[0])], [None], [_group(thscode=[])],
])
def test_groups_must_be_unique_ordered_and_complete(groups):
    with pytest.raises(batch.BatchError):
        _parse(_raw(*groups))


@pytest.mark.parametrize("raw", [
    "{}", "null", '[1]', '{"code":false}', '{"code":0,"code":0}',
    '{"code":0,"data":null}', '{"code":0,"data":{"item":[],"item":[]}}',
    _raw(_group()).replace('"ticker":', '"ticker":"600519","ticker":'),
    _raw(_group()) + "payload", pytest.param("中" * (batch.MAX_BYTES // 3 + 1), id="wide-text"),
])
def test_malformed_or_oversized_wire_text_is_rejected_without_echo(raw):
    with pytest.raises(batch.BatchError) as error:
        _parse(raw)
    assert str(error.value) == error.value.reason and "payload" not in str(error.value)


@pytest.mark.parametrize("args", [
    ("other", SYMBOLS, 2016, 2025), ("income", (), 2016, 2025),
    ("income", ["000858.SZ"], 2016, 2025), ("income", SYMBOLS * 4, 2016, 2025),
    ("income", SYMBOLS[:1] * 2, 2016, 2025), ("income", ("600519.SH&key=bad",), 2016, 2025),
    ("income", SYMBOLS, 2015, 2025), ("income", SYMBOLS, 2022, 2020),
    ("income", SYMBOLS, True, 2020), ("income", SYMBOLS, 1970, 1971),
])
def test_invalid_request_arguments_are_refused_locally(args):
    with pytest.raises(batch.BatchError):
        batch.request_params(*args)


def _mock(monkeypatch, body, status=200, *, url=batch.BASE_URL, key=KEY, error=None):
    seen = []
    config = SimpleNamespace(api_key=key, base_url=url, timeout_seconds=7)
    monkeypatch.setattr(batch, "HithinkFinanceDataSource", lambda: config)

    def open_request(request, *, timeout):
        seen.append((request, timeout))
        if error is not None:
            raise error
        if status != 200:
            raise HTTPError(request.full_url, status, KEY, {}, BytesIO(body))
        stream = BytesIO(body)
        stream.getcode = lambda: status
        return stream

    def opener(handler):
        assert isinstance(handler, batch._NoRedirect)
        assert handler.redirect_request(None, None, 302, "", {}, "https://example.org") is None
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(batch, "build_opener", opener)
    return seen


@pytest.mark.parametrize("kind", ["income", "cash_flow", "balance"])
def test_fetch_uses_one_bounded_annual_query_and_preserves_exact_text(monkeypatch, kind):
    raw = "  " + _raw(_group()) + "\n"
    seen = _mock(monkeypatch, raw.encode())
    assert batch.fetch(kind, SYMBOLS, 2015, 2024) == raw
    [(request, timeout)] = seen
    assert timeout == 7 and request.get_method() == "GET"
    assert KEY not in request.full_url and KEY not in request.headers.values()
    assert request.unredirected_hdrs.get("X-api-key") == KEY
    assert request.full_url.startswith(batch.BASE_URL+batch.PATHS[kind]+"?")
    assert parse_qs(urlsplit(request.full_url).query) == {
        "thscodes": [",".join(SYMBOLS)], "period": ["annual"],
        "start": ["1420041600000"], "end": ["1735574400000"],
    }


@pytest.mark.parametrize(("status", "body", "expected"), [
    (302, b"", "redirect"), (401, b"", "unauthorized"),
    (429, b'{"code":4001,"message":"daily_limited"}', "daily_limited"),
    (429, b"daily_limited", "daily_limited"), (429, b"<html>", "rate_limited"),
    (200, b'{"code":4001,"message":"daily_limited","data":null}', "daily_limited"),
    (200, b'{"code":4001,"message":"rate_limited"}', "rate_limited"),
    (200, b'{"code":3001}', "no_symbols"), (200, b'{"code":3004}', "no_symbols"),
    (200, b'{"code":3002}', "not_ready"),
    (200, b"\xff", "invalid_utf8"),
    pytest.param(200, b"z" * (batch.MAX_BYTES+1), "response_too_large", id="oversized"),
    (200, json.dumps({"code": 5000, "message": KEY}).encode(), "upstream_error"),
])
def test_no_implicit_retries_or_provider_text_in_errors(monkeypatch, status, body, expected):
    seen = _mock(monkeypatch, body, status)
    with pytest.raises(batch.BatchError) as error:
        batch.fetch("income", SYMBOLS, 2016, 2025)
    assert len(seen) == 1
    assert error.value.reason == str(error.value) == expected and KEY not in repr(error.value)


@pytest.mark.parametrize("url", [
    "http://fuyao.aicubes.cn", "https://fuyao.aicubes.cn@other.invalid",
    "https://fuyao.aicubes.cn.example.org", "https://fuyao.aicubes.cn/bad",
])
def test_no_key_sent_to_different_origin(monkeypatch, url):
    seen = _mock(monkeypatch, b"", url=url)
    with pytest.raises(batch.BatchError, match="invalid_base_url"):
        batch.fetch("income", SYMBOLS, 2016, 2025)
    assert not seen


@pytest.mark.parametrize(("error", "reason"), [
    (TimeoutError(KEY), "timeout"), (URLError(TimeoutError(KEY)), "timeout"),
    (URLError(KEY), "network_error"),
])
def test_transport_errors_suppress_exception_chains(monkeypatch, error, reason):
    _mock(monkeypatch, b"", error=error)
    with pytest.raises(batch.BatchError, match=reason) as raised:
        batch.fetch("balance", SYMBOLS, 2016, 2025)
    assert raised.value.__suppress_context__ and KEY not in str(raised.value)
