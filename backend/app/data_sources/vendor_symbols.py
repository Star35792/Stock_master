"""A 股代码归一化：供应商请求键与项目 ``CODE.EXCHANGE`` 命名之间的映射。

号段规则来自实测的沪深北交易所分段，重点处理两类歧义：

* ``000xxx`` 同时是沪市指数与深市个股，裸代码默认归深市，显式 ``sh`` 前缀
  仅作消歧，不视为矛盾；
* 北交所 920 号段必须先于 9x（沪 B 股）判断，4x/8x 为北交所老号段。

不匹配时抛 ``ValueError``，绝不静默猜测代码，否则会把错误代码当成
"该标的没有数据"或拿到另一只标的的数据。
"""

from __future__ import annotations

import re

#: 000 段中的沪市指数，裸代码请求需要显式 ``sh`` 前缀。
SH_INDEX = frozenset({"000300", "000905", "000016", "000688", "000852", "000010"})

_TICKER_RE = re.compile(
    r"^(?:(sh|sz|bj)(\d{6})|(\d{6})(?:\.(sh|sz|bj|xshg|xshe))?)$", re.IGNORECASE
)
_JQ_SUFFIX = {"xshg": "sh", "xshe": "sz"}


def natural_market(digits: str) -> str:
    """6 位码的自然归属市场，仅用于校验显式前缀是否自相矛盾。"""
    if digits.startswith(("4", "8", "92")):
        return "bj"
    if digits[0] in ("5", "6", "9"):
        return "sh"
    return "sz"


def norm_ticker(code: str, *, stock_only: bool = False) -> str:
    """任意受支持写法 → 纯 6 位数字代码。

    支持 ``600519`` / ``SH600519`` / ``sh600519`` / ``600519.SH`` /
    ``600519.XSHG`` 等。``stock_only`` 拒绝显式沪市指数写法（个股专用接口）。
    """
    raw = str(code).strip()
    matched = _TICKER_RE.match(raw)
    if not matched:
        raise ValueError(
            f"无法把 {code!r} 解析为 6 位股票代码；支持 600519 / SH600519 / "
            "600519.SH / 600519.XSHG（前缀与后缀二选一）"
        )
    digits = matched.group(2) or matched.group(3)
    market = (matched.group(1) or matched.group(4) or "").lower()
    market = _JQ_SUFFIX.get(market, market)
    if market:
        if digits.startswith("000"):
            if market == "bj":
                raise ValueError(f"{code!r} 市场标识与号段矛盾：000xxx 不属北交所。")
            if stock_only and market == "sh":
                raise ValueError(
                    f"{code!r} 指向沪市指数而非个股（沪市无 000xxx 个股），本接口只服务个股。"
                )
        elif market != natural_market(digits):
            raise ValueError(
                f"{code!r} 的市场标识与号段矛盾：{digits} 属 {natural_market(digits)} 市，"
                f"而不是 {market} 市。"
            )
    return digits


def get_prefix(code: str) -> str:
    """代码 → 供应商市场前缀 ``sh`` / ``sz`` / ``bj``，显式前缀或后缀透传。"""
    raw = str(code).strip().lower()
    if raw.endswith((".sh", ".sz", ".bj")):
        return raw[-2:]
    if raw.endswith((".xshg", ".xshe")):
        return "sh" if raw.endswith(".xshg") else "sz"
    if raw.startswith(("sh", "sz", "bj")):
        return raw[:2]
    digits = norm_ticker(raw)
    if digits.startswith("92"):
        return "bj"
    if digits.startswith(("5", "6", "9")):
        return "sh"
    if digits.startswith(("4", "8")):
        return "bj"
    if digits in SH_INDEX:
        return "sh"
    return "sz"


def vendor_quote_key(code: str) -> str:
    """任意受支持写法 → 腾讯行情接口所需的 ``sh600519`` 形式。"""
    return get_prefix(code) + norm_ticker(code)


__all__ = ["SH_INDEX", "get_prefix", "natural_market", "norm_ticker", "vendor_quote_key"]
