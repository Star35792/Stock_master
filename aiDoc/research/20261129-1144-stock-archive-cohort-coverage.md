---
doc_type: evidence
status: current
as_of: 2026-11-29
---

# 主库历史窗口的双窗共同池覆盖

按当前主库留存的可信未复权股票日线，从 8 月 14 日到 11 月 27 日核查 70 个信号日，寻找九月两次对照之外能重建的目标。先用 `audit_stock_decision_coverage` 检查 21 日价量是否已在次开 09:15 前由同值原件覆盖。粗筛在本次留存范围按主板代码、活跃日历和唯一证券日校核，只淘汰不足四只的日期。余下目标按同一个次开截点复算选定 raw ID、六项价量、来源和行时序，并要求每个选定 raw 的同源批次已成功或部分成功并完结，再应用已知公司行为与双窗流动性筛选。候选范围只用输入证据确定。 [前瞻输入契约](20261128-2310-stock-signal-lookback-forward-cohort.md)

| 目标开盘 | 粗筛价量窗口 | 21 日选定价量窗口 | 通过选定行时序 | 通过选定批次 | 双窗共同池 |
| --- | ---: | ---: | ---: | ---: | --- |
| 9 月 24 日 | 3,170 | 3,170 | 3,170 | 3,170 | 2,247 |
| 9 月 28 日 | 3,171 | 3,171 | 3,171 | 3,171 | 2,241 |
| 11 月 9 日 | 3,173 | 0 | 0 | 0 | 0 |
| 11 月 11 日 | 3,159 | 0 | 0 | 0 | 0 |
| 11 月 12 日 | 10 | 10 | 0 | 0 | 0 |
| 11 月 16 日 | 3,177 | 3,154 | 0 | 0 | 0 |
| 11 月 23 日 | 3,179 | 3,179 | 0 | 0 | 0 |
| 11 月 30 日 | 3,173 | 待目标截点 | 待目标截点 | 待目标截点 | 待目标截点 |

其余 62 日的粗筛不足四只。11 月 12、16、23 日有完整选定价量窗的股票均在时序步骤退出。具体为选定 raw 晚于市场更新时间，三个目标分别有 160、50,464、41,327 条证券日倒置。三个目标的输入历史有重叠，这些是按目标算的行数。11 月 23 日的倒置分布在 13 个输入日期，25,432 条来自已知批次 17278。另有较早批次，说明仅核查批次 17278 无法覆盖该目标的全部时序问题。 [既有修订时钟复核](../data/20261128-1303-stock-daily-revision-timestamps.md)

两个通过输入门槛的历史目标，其五日参考期共用 9 月 28、29、30 日和 10 月 8 日，三日单委托参考期也重叠。因此当前历史留存至多提供一段不重叠的五日对照，两段已用于探索，未新增独立样本外配对。按现有合同评估 20 日基线、10 日挑战组及占用期限，下一批有效证据来自按时构建并真实读取的前瞻样本。 [前瞻期限对照](20261129-1136-stock-forward-single-slot-tenure.md)

## 复算

从权威主库所在的 `backend/` 运行 `uv run --no-sync python -B -m scripts.research.audit_stock_decision_coverage --start-date 2026-08-14 --end-date 2026-11-27` 可重建粗筛列。严格步骤以权威主库开启单一只读事务，复用价量血缘和冻结函数。以下片段接受已打开的 `db`，`observed_at` 为实际读取时间。到期前跳过该目标。日期取沪深共同开市日，输出参考期供重叠核查。

```python
from datetime import date, datetime, time, timedelta

from scripts.research.audit_stock_decision_coverage import audit
from scripts.research.audit_stock_signal_lookback import (
    _complete_histories,
    _ordered_lineage,
    _price_history,
)
from scripts.research.challenge_stock_factor_increment import _future_sessions
from scripts.research.challenge_stock_signal_lookback_pair import _completed_batches, freeze_pair
from scripts.research.freeze_stock_condition_candidates import PICKS, SHANGHAI, _sessions

for row in audit(db, date(2026, 8, 14), date(2026, 11, 27)):
    if row["lookback_ready_preopen"] < PICKS:
        continue
    target = row["earliest_next_open"]
    auction = datetime.combine(target, time(9, 15), SHANGHAI)
    if auction >= observed_at:
        continue
    cutoff = auction - timedelta(microseconds=1)
    dates = _sessions(db, target, cutoff)
    complete = _complete_histories(_price_history(db, dates, cutoff), dates)
    ordered = [rows for rows in complete.values() if all(map(_ordered_lineage, rows))]
    batches = _completed_batches(db, dates, cutoff)
    ready = sum(all(bar[4] in batches for bar in rows) for rows in ordered)
    pair = freeze_pair(db, target, cutoff, require_completed_batches=True)
    print(target, len(complete), len(ordered), ready, pair.shared_pool)
    if pair.candidates:
        print(_future_sessions(db, target))
```

计算只读，沿用留存的日线与批次。覆盖量和重叠结论由独立金融复核重新计算。
