"""离线契约测试：原生吸收的腾讯报价、通达信盘后包与新浪复权因子协议。"""

from __future__ import annotations

import io
import json
import struct
import urllib.error
import zipfile
from datetime import date
from decimal import Decimal

import pytest

from app.data_sources import sina_adjust, tdx_package, tencent
from app.data_sources.vendor_symbols import get_prefix, norm_ticker, vendor_quote_key


class TestVendorSymbols:
    @pytest.mark.parametrize(
        ("code", "digits", "prefix"),
        [
            ("600519", "600519", "sh"),
            ("000001", "000001", "sz"),
            ("000300", "000300", "sh"),
            ("920982", "920982", "bj"),
            ("sh000001", "000001", "sh"),
            ("sz000001", "000001", "sz"),
            ("000001.SH", "000001", "sh"),
            ("600519.XSHG", "600519", "sh"),
        ],
    )
    def test_code_normalization(self, code: str, digits: str, prefix: str) -> None:
        assert norm_ticker(code) == digits
        assert get_prefix(code) == prefix
        assert vendor_quote_key(code) == prefix + digits

    def test_contradictory_market_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="矛盾"):
            norm_ticker("sh832982")
        with pytest.raises(ValueError, match="矛盾"):
            norm_ticker("bj000001")
        with pytest.raises(ValueError, match="沪市指数"):
            norm_ticker("sh000905", stock_only=True)
        with pytest.raises(ValueError, match="支持 600519"):
            norm_ticker("sh600519.XSHE")


def _tencent_line(key: str, values: dict[int, str]) -> str:
    fields = [""] * 53
    fields[1] = "样本股"
    for idx, value in values.items():
        fields[idx] = value
    return f'v_{key}="{ "~".join(fields) }";'


class TestTencentRawQuotes:
    def test_exact_fields_stale_detection_and_key_isolation(self, monkeypatch) -> None:
        normal = _tencent_line(
            "sh600519",
            {3: "1500.25", 4: "1490.00", 37: "12345.6", 39: "20.5",
             44: "8000.0", 45: "18800.0", 46: "8.2", 52: "21.0"},
        )
        stale = _tencent_line("bj832982", {3: "112.60", 4: "112.60", 37: "0"})
        payload = (normal + stale).encode("gbk")

        monkeypatch.setattr(
            tencent.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(payload)
        )
        quotes = tencent.fetch_raw_quotes(["600519.SH", "bj832982"])
        assert set(quotes) == {"600519.SH", "bj832982"}
        assert quotes["600519.SH"]["price"] == Decimal("1500.25")
        assert quotes["600519.SH"]["mcap_yi"] == Decimal("18800.0")
        assert quotes["600519.SH"]["pe_ttm"] == Decimal("20.5")
        assert quotes["600519.SH"]["is_stale"] is False
        assert quotes["bj832982"]["is_stale"] is True
        assert "920xxx" in quotes["bj832982"]["stale_reason"]

    def test_explicit_prefix_does_not_collide(self, monkeypatch) -> None:
        payload = (
            _tencent_line("sh000001", {3: "3200.0", 4: "3180.0"})
            + _tencent_line("sz000001", {3: "11.0", 4: "10.9"})
        ).encode("gbk")
        monkeypatch.setattr(
            tencent.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(payload)
        )
        quotes = tencent.fetch_raw_quotes(["sh000001", "sz000001"])
        assert quotes["sh000001"]["price"] == Decimal("3200.0")
        assert quotes["sz000001"]["price"] == Decimal("11.0")

    def test_has_local_source_no_longer_needs_external_file(self) -> None:
        assert tencent.TencentQuoteDataSource.has_local_source() is True

    def test_decimal_quotes_are_json_serializable_at_snapshot_boundary(
        self, monkeypatch
    ) -> None:
        payload = _tencent_line(
            "sh600519", {3: "1500.25", 4: "1490.00", 37: "12345.6", 39: "20.5"}
        ).encode("gbk")
        monkeypatch.setattr(
            tencent.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(payload)
        )
        quotes = tencent.fetch_raw_quotes(["600519"])
        source = tencent.TencentQuoteDataSource()
        records = source.to_valuation_records(
            quotes, trade_date=date(2026, 12, 30), close_field="price"
        )
        assert records[0].raw_payload is not None
        json.dumps(records[0].raw_payload, allow_nan=False)
        assert isinstance(records[0].raw_payload["price"], str)
        snapshot_quote = {
            key: str(value) if isinstance(value, (float, Decimal)) else value
            for key, value in quotes["600519"].items()
        }
        json.dumps({"quote": snapshot_quote}, allow_nan=False)

    def test_json_safe_recurses_nested_quotes(self) -> None:
        safe = tencent.json_safe({"a": Decimal("1.5"), "b": [{"c": Decimal("2")}]})
        assert safe == {"a": "1.5", "b": [{"c": "2"}]}
        json.dumps(safe, allow_nan=False)


def _make_tdx_zip(
    ymd: str, *, markets: tuple[str, ...] = ("sh", "sz", "bj"), count: int = 1
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for market in markets:
            cod_parts, md1_parts = [], []
            for seq in range(count):
                code = f"{seq:06d}"
                record = bytearray(150)
                record[0:6] = code.encode("ascii")
                struct.pack_into("<H", record, 32, seq)
                record[40:72] = "样本股".encode("gbk").ljust(32, b"\x00")
                cod_parts.append(bytes(record))
                block = bytearray(512)
                struct.pack_into(
                    "<5d", block, 4, 10.0, 11.0, 12.0, 10.5, 11.5
                )  # prev_close, open, high, low, close
                struct.pack_into("<Q", block, 56, 1000)
                struct.pack_into("<d", block, 72, 11500.0)
                md1_parts.append(bytes(block))
            archive.writestr(f"{market}{ymd[2:]}.cod", b"".join(cod_parts))
            archive.writestr(f"{market}{ymd[2:]}.md1", b"".join(md1_parts))
    return buf.getvalue()


class TestTdxDailyPackage:
    def test_parse_and_fetch(self, monkeypatch) -> None:
        monkeypatch.setattr(tdx_package, "TDX_MIN_PRICED", {"sh": 1, "sz": 1, "bj": 1})
        content = _make_tdx_zip("20261230")
        monkeypatch.setattr(tdx_package, "_http_get", lambda *a, **kw: (200, content))
        rows = tdx_package.fetch_daily_package(date(2026, 12, 30))
        assert {r["market"] for r in rows} == {"sh", "sz", "bj"}
        assert rows[0]["close"] == Decimal("11.5000")
        assert rows[0]["amount"] == Decimal("11500.00")
        assert rows[0]["volume"] == 1000
        assert rows[0]["source"] == "tdx"
        assert "20261230.zip" in rows[0]["source_url"]

    def test_missing_package_raises_value_error(self, monkeypatch) -> None:
        monkeypatch.setattr(tdx_package, "_http_get", lambda *a, **kw: (404, b""))
        with pytest.raises(ValueError, match="没有通达信盘后包"):
            tdx_package.fetch_daily_package("2026-12-30")

    def test_below_market_minimum_fails_closed(self, monkeypatch) -> None:
        monkeypatch.setattr(tdx_package, "TDX_MIN_PRICED", {"sh": 2, "sz": 1, "bj": 1})
        content = _make_tdx_zip("20261230", markets=("sh",))
        with pytest.raises(RuntimeError, match="实测下限"):
            tdx_package._parse_package(content, "20261230")

    def test_http_error_is_wrapped(self, monkeypatch) -> None:
        def fail(*a, **kw):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(tdx_package.urllib.request, "urlopen", fail)
        with pytest.raises(RuntimeError, match="connection refused"):
            tdx_package.fetch_daily_package("2026-12-30")

    def test_non_finite_value_is_rejected(self, monkeypatch) -> None:
        monkeypatch.setattr(tdx_package, "TDX_MIN_PRICED", {"sh": 1, "sz": 1, "bj": 1})
        content = _make_tdx_zip("20261230", markets=("sh",))
        # 把 close 改成 NaN，结构完整但数值非有限
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            files = {n: archive.read(n) for n in archive.namelist()}
        md1 = bytearray(files["sh261230.md1"])
        struct.pack_into("<d", md1, 36, float("nan"))  # close 字段 [36:44]
        files["sh261230.md1"] = bytes(md1)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as out:
            for name, data in files.items():
                out.writestr(name, data)
        with pytest.raises(RuntimeError, match="非有限数值"):
            tdx_package._parse_package(buf.getvalue(), "20261230")

    def test_invalid_gbk_name_is_rejected(self, monkeypatch) -> None:
        monkeypatch.setattr(tdx_package, "TDX_MIN_PRICED", {"sh": 1, "sz": 1, "bj": 1})
        content = _make_tdx_zip("20261230", markets=("sh",))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            files = {n: archive.read(n) for n in archive.namelist()}
        cod = bytearray(files["sh261230.cod"])
        cod[40:42] = b"\xff\xff"  # 非法 GBK 字节
        files["sh261230.cod"] = bytes(cod)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as out:
            for name, data in files.items():
                out.writestr(name, data)
        with pytest.raises(RuntimeError, match="不是 GBK"):
            tdx_package._parse_package(buf.getvalue(), "20261230")


class TestSinaAdjustFactors:
    def test_raw_decode_ignores_trailing_comment(self, monkeypatch) -> None:
        body = (
            "var sh600519qfq="
            + json.dumps(
                {
                    "data": [
                        {"d": "2026-12-30", "f": "1.25"},
                        {"d": "1900-01-01", "f": "1", "s": "1.1", "u": "2.5"},
                    ]
                }
            )
            + " /* base64comment */"
        )
        monkeypatch.setattr(
            sina_adjust.urllib.request,
            "urlopen",
            lambda *a, **kw: io.BytesIO(body.encode("utf-8")),
        )
        rows = sina_adjust.fetch_adjust_factors("600519.SH", "qfq")
        assert rows[0]["factor"] == Decimal("1.25")
        assert rows[1]["split"] == Decimal("1.1")
        assert rows[1]["dividend"] == Decimal("2.5")

    @pytest.mark.parametrize("kind", ["", "invalid"])
    def test_invalid_kind(self, kind: str) -> None:
        with pytest.raises(ValueError, match="kind"):
            sina_adjust.fetch_adjust_factors("600519", kind)

    def test_partial_fund_fields_raise_runtime_error(self, monkeypatch) -> None:
        body = 'var sh600519qfq={"data":[{"d":"2026-12-30","f":"1","s":"1.1"}]}'
        monkeypatch.setattr(
            sina_adjust.urllib.request,
            "urlopen",
            lambda *a, **kw: io.BytesIO(body.encode("utf-8")),
        )
        with pytest.raises(RuntimeError, match="s/u 格式异常"):
            sina_adjust.fetch_adjust_factors("600519", "qfq")

    def test_response_without_json_raises(self, monkeypatch) -> None:
        monkeypatch.setattr(
            sina_adjust.urllib.request,
            "urlopen",
            lambda *a, **kw: io.BytesIO(b"<html>error</html>"),
        )
        with pytest.raises(RuntimeError, match="无 JSON"):
            sina_adjust.fetch_adjust_factors("600519", "qfq")
