---
doc_type: decision
status: current
as_of: 2026-12-28
note: QuantsPlaybook 本地研究入口及采集交接。只读已有数据，不触发采集、回测、因子发布或交易。
---

# QuantsPlaybook 研究入口与数据缺口

返回[路线图](../plans/roadmap.md)。本项目在 [QuantsPlaybook 固定版本](https://github.com/hugo2046/QuantsPlaybook/tree/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39)的研究问题中选取可独立验证的部分，按本地价格单位、交易日历、来源与除权口径重新实现。下表中的覆盖是单日检查，无收益、参数优劣或交易结论。

| 想核对什么 | 入口与口径 | 已核实的边界 |
| --- | --- | --- |
| 行业相对强弱 | [industry_rotation](20261228-1716-playbook.md) | 固定 12 只行业 ETF 共同的 319 个收盘，2026-12-25 可算。有固定样本偏差。 |
| 股票均线、动量、换手 | [stock_path_snapshot](20261228-1726-stock-path.md) | 量价、原生换手率和流通股本代理值分开。原生换手缺失不影响量价。 |
| 归档股本能否复用 | [stock_path_snapshot 加归档选项](20261228-1745-archived-shares.md) | 三股各 33 天发布缺口中，28 天有可核对原件，还有 5 天待查。 |
| 财务质量及负债 | [financial_quality_audit](20261228-1731-annual-quality.md) 和[年末负债率](20261228-1809-annual-leverage.md) | 保留盈利、周转、现金及总负债分项。缺负债期限拆分、未确认独立第二来源时，相关指标及总分留空。 |
| 指数高低点关系 | [index_range_strength](20261228-1756-index-range.md) | 沪深 300 主库单独满足 618 日，旧温层单独有 240 日，不拼接。 |
| 振幅分组与上下影线 | [stock_candle_snapshot](20261228-1806-stock-candles.md) | 三股各有 25 日，可算 20 日分组与影线统计。 |
| 分钟数据还差什么 | [intraday_coverage](20261228-1816-intraday-impact.md) | 只核验归档。高冲击成交均价算法仅有合成验证，仍缺可信分钟输入。 |

## 复核股本缺口

从持有本机数据且已含本批代码的 `backend/` 目录执行。仍在并行工作树时，改用下一节的等价只读命令。

```powershell
$report = .\.venv\Scripts\python.exe -B -m scripts.research.stock_path_snapshot --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill --review-archived-shares | ConvertFrom-Json
$report | Select-Object status, reason, release
$report.archived_review.collection_hint
$report.archived_review.receipts | Group-Object status, reason | Select-Object Name, Count
```

- 2026-12-25 观察，000001.SZ、600000.SH、600519.SH 均有连续 120 个可信未复权收盘。三股各有 14 日缺可空的 `selected_raw_id`，明细在 `missing_raw_id_dates`。不能据此声称原始行已逐条认证。在本次请求的可见股票中，若有原始编号，非正或重复的编号会中断相应序列，并影响该股的输入摘要。
- 归档逐页核验通过 336 页、156,280 行，其中 156,107 行与可信日线价格相符并参与当日对账。未找到单日归档的 5 日为 **2026-11-11、2026-12-22、2026-12-23、2026-12-24、2026-12-25**。当前股本代理的连续 60 日离散度和 120 日收敛仍不足，不能从 28 天的通过数推定已可计算。
- `missing_archive` 表示本次未查到单日记录。最多检查最近 40 个整日未发布的日期，未查项、对账问题、库忙和部分证券已发布分别报告。`collection_hint.candidate_dates` 还要求日期严格早于核验当日（上海时区），且当日至少一只缺口股可使用同一来源。核验失败时提示可能不存在，不能把空响应当作缺口已清零。
- 保留[历史单日入口](../../backend/scripts/ingest/eastmoney/collect_historical_valuations.py)及[原件采集服务](../../backend/app/services/price_value_historical_collection.py)的路径和日期参数 `--trade-date`。提示只供交接，`executed=false`。实际入口会初始化数据库并联网写入原件和任务，入口自身没有显式获取写锁。`requires_write_lock` 表示执行前提。今后如另行授权补采，须先核对区间任务、发布状态与已有批次，按主库写锁规则串行处理。此轮未执行。
- 用户采集完成后，重跑前面的只读命令可检查新原件。新版本已发布时，指定新 `--release-tag` 后另查发布结果。归档核验不会更改旧版温层或原生换手率。

## 并行工作树

此段仅用于代码仍在同级 `stock_master_playbook`、数据和虚拟环境在原工作树的情形。保持当前目录为原工作树的 `backend/`。以下 PowerShell 片段只设置当前会话变量和单个解释器的搜索路径，不修改环境文件或复制数据。行业 ETF 读取器须保留原工作树的数据归属校验，因此该项使用原有已核验的采集模块。

```powershell
$code = (Resolve-Path -LiteralPath '..\..\stock_master_playbook\backend').Path
$playbook = @'
import runpy, sys
from pathlib import Path
root = Path(sys.argv.pop(1)).resolve(strict=True)
entry = sys.argv.pop(1)
if entry == 'industry_rotation':
    import scripts.research
    scripts.research.__path__.append(str(root / 'scripts' / 'research'))
else:
    sys.path.insert(0, str(root))
runpy.run_module('scripts.research.' + entry, run_name='__main__')
'@
$report = & .\.venv\Scripts\python.exe -B -c $playbook $code stock_path_snapshot --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill --review-archived-shares | ConvertFrom-Json
$report.archived_review.collection_hint | ConvertTo-Json
```

检查其他项目时，保留上面的 `$playbook` 和 `$code` 两个变量，按需单独执行以下命令。各研究说明也提供了整合后的标准 `-m` 入口。

```powershell
& .\.venv\Scripts\python.exe -B -c $playbook $code index_range_strength --as-of 2026-12-25 --main-market
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_candle_snapshot --as-of 2026-12-25 --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill
& .\.venv\Scripts\python.exe -B -c $playbook $code financial_quality_audit --as-of 2026-12-25 --symbol 600519.SH
& .\.venv\Scripts\python.exe -B -c $playbook $code industry_rotation --as-of 2026-12-25
& .\.venv\Scripts\python.exe -B -c $playbook $code intraday_coverage --as-of 2026-11-20 --symbol 601997.SH --release-tag 20261226-1755-delisted-daily-backfill
```

## 未采用的口径

- [时段残差研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/APM因子模型/py/APM因子模型.ipynb)已注明逐日截面回归中指数列与截距共线，无法辨识指数效应。这部分未接入。
- [振幅研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/振幅因子的隐藏结构/notebook/振幅因子的隐藏结构.ipynb)的示例用条件乘积再平均，会让组外观察以零值进入分母。本地只在选中组内归一化，分组选用对称且固定的尾部权重。
- [分钟研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/聪明钱因子模型的2.0版本/notebook/聪明钱因子模型的%202.0%20版本.ipynb)中按时段收盘价和成交量算均价的近似值未采用。只有成交额、成交股数及日锚均可核验后，才可讨论成交均价与分组差异。
- 未移植外部交易规则、回测框架、模型权重、账户、凭据或供应商样本。所有观察均保留事后研究限制，不能切换默认策略、晋级或发单。
