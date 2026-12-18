---
doc_type: evidence
status: current
as_of: 2026-12-18
note: >-
  因子 IC 证据全量补跑完成的结果记录：有 rank_ic_1d 的因子从 10 个涨到 51 个，
  7 个因子域全覆盖，「有值无证据」的原始因子清零。取代
  ../data/20261218-1040-data-completion-audit.md 中「10 个因子有 IC 证据」的
  过时结论（该文档其余部分仍有效）。
---

# 因子 IC 证据补跑完成（2026-12-18）

> 本文记录一次「用错复权口径 → 纠正 → 补全」的完整闭环，以及补全后的
> 因子证据全景。取代 `20261218-1040-data-completion-audit.md` §0/§4 里
> 「10 个因子有 IC 证据、其余 9 域 0 证据」的结论。

## 1. 结论

| 指标 | 补跑前 | 补跑后 |
| --- | --- | --- |
| 有 `factor_profile` 的去重因子 | 10 | 56 |
| 有 `rank_ic_1d`（真 IC 证据）的因子 | 10 | **51** |
| 「有值但无任何 rank_ic」的原始因子 | 46 | **0** |

- 有 IC 证据的因子覆盖 **7 个 category**：price_volume_risk 16、
  fundamental_quality 12、valuation 8、sentiment 5、financial_health 4、
  capital_flow 3、industry_prosperity 3。
- 剩余 4 个 category（macro / policy / earnings_revision / 部分 valuation）
  无 IC 证据的原因**不是没跑**，而是**数据源断供**（因子值 `total_rows=0`
  或截面太短）。

## 2. 过程：一次「假成功」与纠正

1. 首轮全量补跑用 `--adjust-type qfq`，耗时 59m、exit 0，但结果是**假成功**：
   profile 的分布统计（mean/std/min/max/p01/p99/coverage）写入，`ic_*`/`rank_ic_*`
   却全为 NULL，因子数涨到 56 但「有 IC 的因子」仍是 10 个。
2. **根因**：`market.daily_bar` 只有 `adjust_type='none'` 一种口径（qfq 历史早在
   2026-10-21 拆分时移入 Parquet 温层，控制面不再存 qfq 行）；`factor_cross_section`
   的 forward-return 计算走 `DailyBarRepository.list_for_factor_calculation`，是
   **精确匹配 `adjust_type==adjust_type`** 去查控制面 `daily_bar`、且不走温层。
   传 `qfq` 查到 0 行 forward bar → forward return 全空 → IC 全 NULL。
3. 纠正为 `--adjust-type none` 全量重跑（51m、exit 0），upsert 按
   `(factor_name, factor_version, trade_date)` 键覆盖同键行、把 IC 填进去，
   无需手动清理 qfq 留下的空 IC 行。

## 3. 各因子 mean rank_ic 速览（供准入/方向参考）

按 mean rank_ic 绝对值降序的显著项（完整 51 项见 `factor.factor_profile`）：

| factor | version | 日期数 | 最新 | mean rank_ic |
| --- | --- | --- | --- | --- |
| roe_stability_3y | v1 | 30 | 12-16 | +0.191 |
| sales_to_price | v1 | 9 | 10-19 | +0.117 |
| receivable_growth_revenue_gap | v1 | 40 | 12-16 | -0.110 |
| volatility_5 | v1-qfq | 32 | 12-16 | -0.098 |
| residual_volatility_60 | v1-qfq | 32 | 12-16 | -0.076 |
| interest_coverage | v1 | 40 | 12-16 | +0.067 |
| operating_margin_ttm | v1 | 43 | 12-16 | +0.058 |
| reversal_5 | v1-qfq | 32 | 12-16 | +0.057 |
| roa_ttm | v1 | 43 | 12-16 | +0.047 |
| book_to_price | v1 | 9 | 10-19 | +0.043 |
| volume_stability_20 | v1-qfq | 162 | 12-16 | +0.044 |
| max_drawdown_20 | v1-qfq | 162 | 12-16 | +0.034 |

> 注意：多数 `v1` 因子的截面历史仍很短（30~44 交易日，从 2026-09-30 起），
> 估值域因子只到 10-19。mean rank_ic 是「证据起点」而非「稳定结论」，
> 进策略前仍需按 `decision-factor-framework` 的准入闸门（PIT 状态、端点价差、
> 覆盖天数下限）复核。

## 4. 剩余缺口（数据源，非计算）

- **valuation 域**：`market_cap` / `book_to_price` / `earnings_yield` /
  `sales_to_price` 只到 2026-10-19（`valuation_snapshot` 断供，见
  `20261218-1040-data-completion-audit.md` §2）。
- **macro / policy / earnings_revision** 域：因子值 `total_rows=0`，数据源仍缺，
  需按 `aiDoc/data/source-ingestion-policy.md` 补可信时点化数据源后才能出 IC。
- 以上缺口与「10 因子 → 51 因子」的补跑无冲突：本次补跑只把**已有因子值**
  的因子跑出 IC，未新增数据源。
