---
doc_type: evidence
status: current
as_of: 2026-11-29
---

# 预算递补触价的到期时点和单委托顺序

固定 10 日预算递补版的新增触及及限价。11 月 29 日向 BaoStock 补采两个证券日，各留存一条未复权日线和 48 根五分钟线。前一开市日与样本日的本地可信未复权日线共四个证券日，均核实选定盘后原件和同源完结批次。两份 BaoStock 日线的开、高、低、收、股数和成交额均与同花顺可信日线一致，所报前收等于本地前一开市日收盘，均报正常交易且非 ST。 [递补原榜及限价](20261129-1116-stock-affordable-rank-challenge.md) · [BaoStock 字段说明](https://baostock.com/mainContent?file=DailyUpdates.md)

| 证券及样本日 | 前一开市日收盘 | 规则推算涨停／跌停 | 技术限价与一手含费预留 | 五分钟聚合对可信日线 |
| --- | ---: | --- | --- | --- |
| 603528.SH，9 月 24 日 | 6.58 | 7.24／5.92 | 6.50／655.038155 元 | OHLC、8,039,900 股、52,670,544.00 元均相符 |
| 002951.SZ，9 月 28 日 | 16.98 | 18.68／15.28 | 16.25／1,630.095388 元 | 高点 17.10／17.18 不同，其余三价、9,997,400 股、162,616,503.00 元相符 |

两个限价均在普通主板规则推算的带内。当前缓存价带与推算一致，可信日线的选定原件均缺交易所原始上下限及 ST 字段，原始执行字段血缘核验为 0/2。分钟高点差异保留分源。状态、推算价带和活动窗的证据均为事后诊断，委托受理及成交待证。 [上交所交易规则](https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml) · [深交所交易规则](https://docs.static.szse.cn/www/lawrules/rule/trade/W020260424690713155663.pdf)

## 到期时点

按五分钟段首和段末都严格处于活动窗内的既有规则，竞价混合桶和端点重合桶另记。09:30 与 09:35 起始的结果一致，允许等于限价也得到相同的计数及首个完整桶。

| 截止时间 | 603528.SH 完整桶／相交边界 | 002951.SZ 完整桶／相交边界 |
| --- | --- | --- |
| 14:50 | 0／14:55 | 40／14:50、14:55 |
| 14:55 | 0／14:55、15:00 | 41／14:55、15:00 |
| 14:57 | 1／15:00 | 42／15:00 |

603528.SH 的唯一完整下穿桶末标签为 14:55，最低 6.49 元，成交量 524,200 股。002951.SZ 的首个完整下穿桶末标签为 09:45，最低 16.11 元，成交量 1,086,000 股。桶量是该段总量，尚无触发后在限价内可用的股数与队列证据。提前到期对两个样本的影响不同，保留 14:57 作为后续活动窗的对照。 [边界桶口径](20261128-2349-stock-short-window-minute-budget.md)

## 单委托顺序

两只新增触价证券均为全池第 5，预算递补后分别位于第 3 和第 4 席。9 月 24 日的首席 601298.SH 在前三日的可信低点均高于 9.59 元限价。9 月 28 日的首席 002705.SZ 在目标首日最低 11.87 元，高于 11.65 元限价，次日最低 11.46 元。采用每次开盘决策只分配一张委托的模型时，只要首席已过批准门槛并获得当日名额，后排的同日触价就无法使用这张名额。此前席位被跳过的情景须用各自的盘前资格及实际队列核证。后续比较单委托策略时先确定名额归属和有效时段，再统计该名额上的触价。研究账本为 100,000 元现金、空仓、零委托、零成交。 [单委托情景合同](20261125-0947-conditional-order-fill-paths.md)

## 收据和复算

| 证券 | 频率 | 快照／批次 | 北京时间实收 | 规范报文 SHA-256 |
| --- | --- | --- | --- | --- |
| 603528.SH | 日线 | 11722／17621 | 11:19:34.202672 | `181c0458a3a228d1e618ad0f11754ab4fd346d43d50a95b7dfde7b9b257379a7` |
| 603528.SH | 五分钟 | 11723／17622 | 11:19:34.552742 | `b12fb19b6ac9d8a3371df163732c99f22a379dd73cdab091838cbf1ff3d4c73d` |
| 002951.SZ | 日线 | 11724／17623 | 11:19:34.702649 | `cc1b9b7bec67ed658c7fcddc7243339d83b9eb4dc45a8479db0f6cf459afc40e` |
| 002951.SZ | 五分钟 | 11725／17624 | 11:19:34.783253 | `837552163442de97a4d775698a1c0e0ec775e62047c1404a6d07211453d69a96` |

四份原始 JSON 在主库共 13,729 字节。沿用 raw 专用采集契约，主库文件大小仍为 8,199,614,464 字节。用 `challenge_stock_signal_lookback_pair --affordable-seats` 复算原榜和递补后的价格标签。日线收据用 [`_read_receipt`](../../backend/scripts/research/audit_stock_touch_windows.py) 核验，规则价带用 [`inferred_band`](../../backend/scripts/research/audit_stock_historical_bands.py) 核对。以下程序从 `backend/` 执行，用环境中的 Python 3.13 复算分钟时段。隔离检出时将 `settings.metadata_db_path` 换成权威主库的绝对路径。

```python
from datetime import date, datetime, time
from decimal import Decimal

import duckdb

from app.config.settings import settings
from scripts.research.audit_stock_touch_windows import SHANGHAI, _read_minutes, detect

samples = (
    ("603528.SH", date(2026, 9, 24), Decimal("6.50"), 11723),
    ("002951.SZ", date(2026, 9, 28), Decimal("16.25"), 11725),
)
as_of = datetime.now(SHANGHAI)
with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
    db.execute("SET TimeZone='UTC'")
    db.execute("BEGIN TRANSACTION")
    for symbol, day, limit, snapshot in samples:
        _, bars = _read_minutes(db, symbol=symbol, day=day, snapshot_id=snapshot, as_of=as_of)
        for start in (time(9, 30), time(9, 35)):
            for expiry_minute in (50, 55, 57):
                result = detect(
                    bars, activate=datetime.combine(day, start, SHANGHAI),
                    expire=datetime.combine(day, time(14, expiry_minute), SHANGHAI),
                    allow_equal=False, limit=limit,
                )
                print(symbol, start, expiry_minute, len(result["inside"]),
                      [bar.end.strftime("%H:%M") for bar in result["boundary"]])
```

T2 金融独立复核用独立 SQL 与定点计算复算原始收据、完整桶、三档到期边界和规则价带，核对名次与单委托时序的适用条件。
