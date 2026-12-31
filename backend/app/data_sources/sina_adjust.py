"""新浪复权因子序列 —— 跨源对账用的独立复权口径。

新浪 ``qfq`` 因子是**除数**（前复权价 = 不复权价 ÷ factor），而项目 v1 因子
是**乘数**，对账时须先统一方向再比数值。ETF/LOF 另含 ``split`` / ``dividend``
两列，用于 s/u 等差+折算口径。

响应形如 ``var sh600519qfq={...}`` 且末尾挂着 base64 注释块，不能用 ``$``
锚定正则；从第一个 ``{`` 起用 ``raw_decode`` 让解析器在 JSON 结束处停下。
"""

from __future__ import annotations

import json
import re
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any

from app.data_sources.vendor_symbols import get_prefix, norm_ticker

_SINA_URL = "https://finance.sina.com.cn/realstock/company/{symbol}/{kind}.js"
_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://finance.sina.com.cn/",
}


def _decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise RuntimeError(f"新浪复权因子 {field} 不是有效数值: {value!r}") from exc
    if not number.is_finite():
        raise RuntimeError(f"新浪复权因子 {field} 不是有限数值: {value!r}")
    return number


def fetch_adjust_factors(code: str, kind: str = "qfq") -> list[dict[str, Any]]:
    """取单只标的的复权因子序列（按日期倒序，最新在前）。"""
    if kind not in ("qfq", "hfq"):
        raise ValueError(f"kind 只能是 'qfq' 或 'hfq'，收到 {kind!r}")
    raw = str(code).strip()
    digits = norm_ticker(raw)
    explicit = re.match(r"^(sh|sz|bj)", raw, re.I) or re.search(
        r"\.(sh|sz|bj|xshg|xshe)$", raw, re.I
    )
    prefix = (
        {"xshg": "sh", "xshe": "sz"}.get(explicit.group(1).lower(), explicit.group(1).lower())
        if explicit
        else get_prefix(digits)
    )
    symbol = f"{prefix}{digits}"
    url = _SINA_URL.format(symbol=symbol, kind=kind)
    request = urllib.request.Request(url, headers=_HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            text = response.read().decode("utf-8", errors="replace")
    except Exception as exc:
        raise RuntimeError(f"新浪复权因子请求失败（{symbol}/{kind}）: {exc}") from exc

    brace = text.find("{")
    if brace < 0:
        raise RuntimeError(f"新浪复权因子响应无 JSON（{symbol}/{kind}）: {text[:120]}")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[brace:])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"新浪复权因子 JSON 解析失败（{symbol}/{kind}）: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for item in data.get("data", []):
        row: dict[str, Any] = {"date": item["d"], "factor": _decimal(item["f"], "factor")}
        if "s" in item or "u" in item:
            try:
                row["split"] = _decimal(item["s"], "split")
                row["dividend"] = _decimal(item["u"], "dividend")
            except KeyError as exc:
                raise RuntimeError(
                    f"新浪基金复权因子 s/u 格式异常（{symbol}/{kind}）: 缺少字段 {exc}"
                ) from exc
        rows.append(row)
    return rows


__all__ = ["fetch_adjust_factors"]
