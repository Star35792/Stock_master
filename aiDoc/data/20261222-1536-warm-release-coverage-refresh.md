---
doc_type: evidence
status: snapshot
as_of: 2026-12-22
note: 温层 delta 局部发布，未改写历史 release 与既有研究结论。
---

# 温层覆盖刷新发布（20261222-1540-coverage-refresh）

## 发布内容

在 `20261121-094227-factor-research` 之上以 delta 模式发布局部 release `20261222-1540-coverage-refresh`，把 2026-12-21 的控制库日线、复权因子、因子值以及补采后的三季报导出为可继承的温层表。控制库仍是唯一写入源，未改写父链任何 release。

| 表 | 模式 | 导出行数 | 日期范围 | 说明 |
| --- | --- | ---: | --- | --- |
| market.daily_bar | delta | 514,541 | 2012-05-28 ~ 2026-12-21 | 控制库热窗口；补齐 11-21 至 12-21 股票日线 |
| market.adjustment_factor | delta | 1,188,652 | 2012-05-28 ~ 2026-12-21 | 补齐至 12-21 的 qfq 因子 |
| factor.factor_value | delta | 42,853,738 | 2026-09-30 ~ 2026-12-21 | 含 12-21 全部 200,656 个因子键 |
| fundamental.financial_statement | delta | 188,807 | 2024-01-27 ~ 2026-11-13 | 含补采后 2026Q3 三表 |

新目录 315 MB，`export_warm_layer` 逐表行数校验通过并原子写入 `export_summary.json`（`all_ok=true`）。每张表均以新层优先按业务键合并父链，父层独有历史继续可见。

## 读取核验

通过 `WarmLayerStore.connect(release_tag=None, read_only=True, attach_control=False)` 按默认最新 tag 解析到新 release（父链 16 层），实测：

| 验收项 | 结果 |
| --- | --- |
| `market.daily_bar` | 10,612,497 行，max 2026-12-21；12-21 股票 5,575 行 |
| `market.adjustment_factor` | 11,559,524 行，max 2026-12-21 |
| `factor.factor_value` | 50,176,045 行，max 2026-12-21；12-21 共 200,656 行 |
| `fundamental.financial_statement` | 217,367 行；2026-09-30 有 5,557 只，2024-09-30 仍保留 5,537 只 |
| `market.prices_qfq` | 10,611,926 行，max 2026-12-21 |
| 业务键重复 | 四张表均为 0 |
| 研究读取入口 | `DailyBacktestService.research_release_tag` 为 None，按最新成功 release 解析到新 tag |

`tests/test_warm_layer_release_resolution.py` 与 `tests/test_export_warm_layer_storage.py` 共 19 项通过。未设置 `RESEARCH_RELEASE_TAG` 覆盖，研究读取自动使用最新成功 release。

## 未解决与注意事项

- 新 release 父链已达 16 层上限。下一次再叠加 delta 发布前需先做一次完整或压平发布，否则导出脚本会因父链深度拒绝。
- 2022–2024 中间期财报仍缺（温层 2022Q1–Q3、2023Q1–Q3 仅个位数证券，2024Q1 11 只、Q2 89 只），历史窗口的财务因子与三年 ROE 同期配对仍受限。
- 退市与交易状态表仍为空；估值历史未进入温层；ETF 日线仍止于 11-27 之前。
- 本轮只完成发布与读取核验，未重算因子、未重跑回测，也未改写既有研究结论。
