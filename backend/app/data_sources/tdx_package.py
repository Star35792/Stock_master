"""通达信官网每日盘后包 —— 独立厂商的日线对照源。

项目 ``raw.daily_bar`` 的同花顺系来源共享同一上游，互相"对账"无法发现上游
系统性错误。通达信官网盘后包是另一家厂商的独立产物，用于交叉验证。

包内每个市场是一对文件：``{market}{YYMMDD}.cod``（150 字节/条的代码表）与
``{market}{YYMMDD}.md1``（512 字节/块的行情块）。布局参考 jing2uo/tdx2db
（MIT）的 ``tdx/merge.go``，已用 600519 / 000001 / 920000 与腾讯收盘价对拍。

单元测试口径：个股 ``volume`` 单位为「股」，``amount`` 单位为「元」；指数的
``volume`` 为通达信原值，与项目口径比较时须按 ``security_type`` 归一。
"""

from __future__ import annotations

import io
import math
import re
import struct
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

TDX_PACKAGE_URL = "https://www.tdx.com.cn/products/data/data/g4day/{ymd}.zip"
TDX_BJ_FIRST_DAY = "20220506"
TDX_MIN_PRICED = {"sh": 10000, "sz": 3000, "bj": 50}

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_PRICE_QUANT = Decimal("0.0001")
_AMOUNT_QUANT = Decimal("0.01")


def _normalize_date(value: date | str) -> str:
    """``date`` / ``YYYYMMDD`` / ``YYYY-MM-DD`` → ``YYYY-MM-DD``。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    fmt = "%Y%m%d" if re.fullmatch(r"[0-9]{8}", text) else "%Y-%m-%d"
    try:
        return datetime.strptime(text, fmt).date().isoformat()
    except ValueError as exc:
        raise ValueError(f"无法识别的日期 {value!r}") from exc


def _decimal(value: float, quant: Decimal) -> Decimal:
    if not math.isfinite(value):
        raise ValueError("行情块出现非有限数值")
    return Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP)


def _http_get(
    url: str,
    *,
    timeout: float | tuple[float, float] = 90,
    allow_status: tuple[int, ...] = (),
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in allow_status:
            return exc.code, b""
        raise RuntimeError(f"请求 {url} 失败: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"请求 {url} 失败: {exc.reason}") from exc


def _parse_package(content: bytes, ymd: str) -> list[dict[str, Any]]:
    """解析一个交易日 zip 包，返回逐标的原始行（Decimal 价格与金额）。"""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = set(archive.namelist())
        rows: list[dict[str, Any]] = []
        for market in ("sh", "sz", "bj"):
            cod_name, md1_name = f"{market}{ymd[2:]}.cod", f"{market}{ymd[2:]}.md1"
            if (
                market == "bj"
                and ymd < TDX_BJ_FIRST_DAY
                and cod_name not in names
                and md1_name not in names
            ):
                continue  # 该日之前尚无北交所文件；之后缺文件按格式改变报错
            if cod_name not in names or md1_name not in names:
                raise RuntimeError(f"通达信盘后包缺少 {cod_name}/{md1_name}，格式可能已变")
            cod, md1 = archive.read(cod_name), archive.read(md1_name)
            if len(cod) % 150 or len(md1) % 512:
                raise RuntimeError(f"{market} 代码表或行情块长度不是整块，文件可能被截断")
            if len(cod) // 150 != len(md1) // 512:
                raise RuntimeError(
                    f"{market} 代码表 {len(cod) // 150} 条、行情块 {len(md1) // 512} 块，对不上"
                )
            before, codes, seqs = len(rows), set(), set()
            for offset in range(0, len(cod), 150):
                record = cod[offset : offset + 150]
                code = record[0:6].rstrip(b"\x00 ").decode("ascii", "replace")
                seq = struct.unpack("<H", record[32:34])[0]
                if not re.fullmatch(r"[0-9]{6}", code):
                    raise RuntimeError(f"通达信盘后包 {market} 代码表出现非 6 位数字代码 {code!r}")
                if code in codes or seq in seqs:
                    raise RuntimeError(
                        f"通达信盘后包 {market} 代码表有重复的代码 / 行情块序号"
                        f"（{code!r}, seq={seq}）"
                    )
                codes.add(code)
                seqs.add(seq)
                block = md1[seq * 512 : (seq + 1) * 512]
                if len(block) != 512:
                    raise RuntimeError(f"{market}{code} 行情块越界（seq={seq}）")
                prev_close, open_, high, low, close = struct.unpack("<5d", block[4:44])
                amount = struct.unpack("<d", block[72:80])[0]
                if not all(
                    math.isfinite(v) for v in (prev_close, open_, high, low, close, amount)
                ):
                    raise RuntimeError(f"通达信盘后包 {market}{code} 行情块出现非有限数值")
                if close <= 0:
                    continue  # 通达信自编板块指数当日无价，整块为 0，不是证券
                volume = struct.unpack("<Q", block[56:64])[0]
                raw_name = record[40:72].split(b"\x00")[0]
                try:
                    name = raw_name.decode("gbk").strip()
                except UnicodeDecodeError as exc:
                    raise RuntimeError(
                        f"通达信盘后包 {market}{code} 的名称不是 GBK，文件可能已损坏"
                    ) from exc
                if not name:
                    raise RuntimeError(f"通达信盘后包 {market}{code} 有价格却没有名称")
                rows.append(
                    {
                        "date": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
                        "market": market,
                        "code": code,
                        "name": name,
                        "prev_close": _decimal(prev_close, _PRICE_QUANT),
                        "open": _decimal(open_, _PRICE_QUANT),
                        "high": _decimal(high, _PRICE_QUANT),
                        "low": _decimal(low, _PRICE_QUANT),
                        "close": _decimal(close, _PRICE_QUANT),
                        "volume": volume,
                        "amount": _decimal(amount, _AMOUNT_QUANT),
                    }
                )
            # 逐市场核对下限：只查总行数会让沪深撑过门槛、北交所静默缺失
            if len(rows) - before < TDX_MIN_PRICED[market]:
                raise RuntimeError(
                    f"通达信盘后包 {market} 市场只有 {len(rows) - before} 条有价记录"
                    f"（实测下限 {TDX_MIN_PRICED[market]}），文件可能残缺或格式已变"
                )
    return rows


def fetch_daily_package(value: date | str) -> list[dict[str, Any]]:
    """下载并解析某一交易日的通达信官网盘后包。

    非交易日、当日包尚未发布或早于官网保留范围时返回 404，抛 ``ValueError``，
    不返回空表；压缩包损坏、市场文件缺失或行数不足抛 ``RuntimeError``。
    """
    ymd = _normalize_date(value).replace("-", "")
    url = TDX_PACKAGE_URL.format(ymd=ymd)
    status, content = _http_get(url, timeout=(10, 90), allow_status=(404,))
    if status == 404:
        raise ValueError(
            f"{value} 没有通达信盘后包：非交易日、当日包尚未发布（通常收盘后数小时），"
            "或早于官网保留范围（实测 2021-01-04 已没有）"
        )
    if not content.startswith(b"PK"):
        raise RuntimeError("通达信盘后包不是 zip 文件，可能是错误页")
    try:
        rows = _parse_package(content, ymd)
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise RuntimeError(f"通达信盘后包 {url} 无法解压: {type(exc).__name__}: {exc}") from exc
    fetched_at = datetime.now(UTC).isoformat()
    for row in rows:
        row["source"] = "tdx"
        row["source_url"] = url
        row["fetched_at"] = fetched_at
    return rows


__all__ = ["TDX_BJ_FIRST_DAY", "TDX_MIN_PRICED", "TDX_PACKAGE_URL", "fetch_daily_package"]
