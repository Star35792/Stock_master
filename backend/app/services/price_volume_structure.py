"""One research-only close, with the price and adjustment evidence used to compute it."""

import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal, localcontext
from hashlib import sha256

from app.config.data_contracts import (
    PRODUCTION_ADJUSTMENT_FACTOR_SOURCE,
    PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
)
from app.factors.price_volume_structure import LOOKBACK, VERSION, Bar, measure
from app.market.stock_board import stock_board
from app.repositories.market import price_volume_window as window
from app.repositories.warm_layer import WarmLayerStore


def _bar(symbol: str, row: window.PriceRow, active_id: str) -> Bar:
    fields = (
        row.high, row.low, row.close, row.volume, row.multiplier, row.curated_high,
        row.curated_low, row.curated_close, row.curated_volume, row.curated_factor,
    )
    if (type(row.raw_id) is not int or row.raw_id <= 0
            or not (row.source or "").strip() or not (row.release_id or "").strip()
            or any(not isinstance(v, Decimal) or not v.is_finite() or v <= 0 for v in fields)):
        raise ValueError(f"{row.trade_date} 缺少有效行情、复权系数或来源凭证")
    if row.release_id != active_id or row.multiplier != row.curated_factor:
        raise ValueError(f"{row.trade_date} 仅支持当前版本的原系数，暂不支持跨版重标")
    with localcontext(prec=48):
        adjusted = tuple(v*row.multiplier for v in (row.high, row.low, row.close))
    if (adjusted != (row.curated_high, row.curated_low, row.curated_close)
            or row.volume != row.curated_volume):
        raise ValueError(f"{row.trade_date} 前复权文件与可信日线或复权系数不一致")
    return Bar(symbol, row.trade_date, *adjusted, row.volume)


def inspect_close(symbol: str, trade_date: date, *, store: WarmLayerStore | None = None) -> dict:
    """Only current, directly reconcilable QFQ observations. No rebasing or publication."""
    symbol = symbol.strip().upper()
    if stock_board(symbol) is None:
        raise ValueError("请输入带交易所后缀的 A 股代码")
    source = store or WarmLayerStore()
    tag = source.latest_release_tag
    with source.connect(read_only=True) as con:
        days = window.sessions(con, symbol.split(".")[1], trade_date, LOOKBACK)
        if len(days) != LOOKBACK or days[-1] != trade_date or days != sorted(set(days)):
            raise ValueError("目标日不是开市日或交易日历不足 26 日")
        releases = window.releases(con)
        if ([r.dataset for r in releases] != ["curated.prices_qfq", "market.daily_bar_qfq"]
                or any(not (r.release_id or "").strip() or r.quality_status != "trusted"
                       or not r.min_date or not r.max_date
                       or r.min_date > days[0] or r.max_date < trade_date for r in releases)):
            raise ValueError("当前可信前复权发布版本缺失、重复或未覆盖整个窗口")
        curated, adjustment = releases
        if curated.parent_release_id != adjustment.release_id:
            raise ValueError("前复权文件与当前复权系数的发布血缘不匹配")
        events = window.actions(con, symbol, days[0], trade_date)
        # Curated volume is unadjusted. A change of share units breaks comparability.
        if any(kind != "cash_dividend" or any(ratios) for _, kind, *ratios in events):
            raise ValueError("窗口内有非纯现金公司行动，无法确认原成交量可比")
        rows = window.prices(con, symbol, days[0], trade_date)
        if window.releases(con) != releases:
            raise ValueError("读取期间前复权版本已变化")
    if tag != source.latest_release_tag:
        raise ValueError("读取期间温层版本已变化")
    if [r.trade_date for r in rows] != days:
        raise ValueError("缺少连续 26 日可信日线或前复权数据，或存在重复日期")
    bars = [_bar(symbol, r, adjustment.release_id) for r in rows]
    result = measure(bars, sessions=days, trade_date=trade_date)
    if result is None:
        raise ValueError("价量窗口不完整")
    identity = (VERSION, symbol, days, rows, events, releases, tag)
    return dict(
        research_only=True, pit_verified=False, version=VERSION, symbol=symbol,
        trade_date=trade_date, start_date=days[0], sessions=len(days), adjust_type="qfq",
        warm_release=tag, bar_sources=sorted({r.source for r in rows}),
        adjustment_source=PRODUCTION_ADJUSTMENT_FACTOR_SOURCE,
        adjustment_version=PRODUCTION_ADJUSTMENT_FACTOR_VERSION,
        curated_release=curated.release_id, adjustment_release=adjustment.release_id,
        inputs_sha256=sha256(json.dumps(identity, default=str).encode()).hexdigest(),
        features=asdict(result),
    )
