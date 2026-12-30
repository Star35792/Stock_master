"""A readable view of the verified report. No new backtest or decision logic."""

from decimal import localcontext
from itertools import product

from scripts.research import income_study as study
from scripts.research.income_filings import entry, exits, growth
from scripts.research.income_relative import beta, payout
from scripts.research.income_sequence import lowvol, opportunity
from scripts.research.income_sizing import resize
from scripts.research.income_structure import rules as structure
from scripts.research.income_value_decisions import impact, valuation

LABELS = {
    study.OLD: "old",
    study.BASE: "B",
    study.HOLD: "H",
    study.breadth.FULL: "F",
    study.breadth.THREE: "D3",
    study.breadth.FIVE: "D5",
    study.breadth.EIGHT: "D8",
    study.selection.NAME: "S",
    study.holdings.NAME: "A",
    study.industry.UNIQUE: "I",
    study.industry.PRIORITY: "J",
    study.decisions.panel.NAME: "M",
    study.decisions.panel.CONTROL: "C",
    study.decisions.panel.SCHEDULED: "T",
    study.decisions.demand.NAME: "K",
    study.decisions.demand.MATCHED: "D",
    study.decisions.risk.NAME: "V",
    valuation.NAME: "Q",
    valuation.CONTROL: "N",
    valuation.PRICE: "P",
    valuation.LATEST: "Y",
    impact.NAME: "L",
    impact.CONTROL: "X",
    lowvol.NAME: "G",
    lowvol.CONTROL: "R",
    lowvol.SHORT: "U",
    opportunity.NAME: "E",
    opportunity.CONTROL: "Z",
    entry.ORDINARY: "OA",
    entry.ORDINARY_CONTROL: "OC",
    entry.BANK: "BA",
    entry.BANK_CONTROL: "BC",
    exits.ORDINARY: "OS",
    exits.ORDINARY_CONTROL: "OP",
    exits.BANK: "BS",
    exits.BANK_CONTROL: "BP",
    beta.NAME: "RB",
    beta.CONTROL: "RM",
    payout.NAME: "RA",
    payout.CONTROL: "RC",
    resize.ADD: "VA",
    resize.CUT: "VS",
    resize.NAME: "VT",
    resize.CONTROL: "VC",
    structure.PULLBACK: "PQ",
    structure.WINDOW: "PW",
    structure.MATCHED: "PM",
    structure.BREAKOUT: "PB",
    structure.SELL: "PS",
    structure.STALL: "PL",
    growth.NAME: "GX",
    growth.ORDINARY_QUEUE: "GO",
    growth.PROFIT: "GP",
}


def _number(value, scale=1, places=2):
    if value is None:
        return "—"
    scaled = value * scale
    if scaled and not round(scaled, places):
        return f"{scaled:.2g}"
    return f"{scaled:z.{places}f}"


def _table(columns, rows):
    def line(cells):
        return "| " + " | ".join(map(str, cells)) + " |"

    alignment = ["---"] + ["---:"] * (len(columns) - 1)
    return "\n".join([line(columns), line(alignment), *map(line, rows)])


def _levels(row):
    return (
        LABELS[row["name"]],
        row["complete"],
        _number(row["median_total"], 100),
        _number(row["median_cagr"], 100),
        _number(row["median_drawdown"], 100),
        _number(row["median_sharpe"], 1, 3),
        row["sharpe_count"],
        _number(row["worst_drawdown"], 100),
        _number(row["median_turnover"]),
        _number(row["median_friction"]),
    )


def _exposure(row):
    risk = row["risk"]
    return (
        LABELS[row["name"]],
        _number(risk["mean_count"]),
        _number(risk["mean_effective"]),
        _number(row["median_exposure"], 100),
        _number(risk["mean_cash_weight"], 100),
        _number(risk["peak_symbol_weight"], 100),
        _number(risk["peak_industry_weight"], 100),
        " / ".join(str(row[k]) for k in ("orders", "trades", "rejected", "pending")),
    )


def _paired(row):
    period = row["continuous"]
    layers = {(x["supplemental"], x["stress"]): x for x in period["layers"]}
    changes = []
    for key in product((False, True), repeat=2):
        layer = layers[key]
        delta = layer["delta"]
        count = str(layer["paired"])
        if layer["sharpe_paired"] != layer["paired"]:
            count += f"（夏普 {layer['sharpe_paired']}）"
        changes.append(
            " / ".join(
                (
                    count,
                    _number(delta["total"], 100),
                    _number(delta["drawdown"], 100),
                    _number(delta["sharpe"], 1, 3),
                )
            )
        )
    return (
        f"{LABELS[row['name']]} - {LABELS[row['reference']]}",
        *changes,
        len(period["common_triple"]),
        len(row["stable"]),
    )


def _industries(row):
    values = row.get("industry", {})
    return (
        LABELS[row["name"]],
        _number(values.get("mean_industries")),
        _number(values.get("mean_effective_industries")),
        _number(values.get("repeated_industry_days")),
        _number(values.get("redundant_stock_days")),
        row["unknown_industry_days"],
    )


def render(report):
    """Expose missing cells explicitly. Medians and decisions come from the paired report."""
    levels = [
        x
        for x in report["levels"][0]
        if x["interval"] == 60 and not x["supplemental"] and not x["stress"]
    ]
    pairs = [x for x in report["contrasts"] if x["interval"] == 60]
    verdict = "，".join(
        f"{LABELS[k]} {'通过' if passed else '未通过'}" for k, passed in report["decisions"].items()
    )
    industry = study.industry.UNIQUE in report["decisions"]
    choices = (
        "H 为八只补空位。I 只买尚未覆盖的行业，J 优先覆盖新行业后允许补同业。"
        if industry
        else "H 为八只补空位，F 改为五只。D3、D5、D8 均限 60% 买入总预算。S 仅重排，A 仅补买旧仓。"
    )
    if study.decisions.panel.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。M 为分组打分，C 为同覆盖三项，T 为新排序定期调整。"
            "K 为成交承接，D 为同数量，V 为持仓风险退出。"
        )
    if valuation.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。Q 比较同股历史股息率，N 为同覆盖原排序，P 只比价格，"
            "Y 只看最近年股息率。L 按成交额衡量下跌冲击，X 保留同一窗口但不按成交额缩放。"
        )
    if lowvol.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。G 先选高股息再筛 240 日低波，R 不筛低波，U 改筛 20 日低波。"
            "E 在持股趋势转弱且替代优势覆盖费用时退出，Z 不限持股动量方向。"
        )
    if entry.ORDINARY in report["decisions"]:
        choices = (
            "H 为八只补空位。首字母 O 为普通企业，B 为银行。"
            "第二个字母 A 为买入排除双重走弱，C 为同业等数剔除，"
            "S 为双重走弱退出，P 为仅按利润下降退出。"
        )
    if beta.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。RB 用市场贝塔判断相对强度，RM 改用市场均值。"
            "RA 在已收股息允许时按组合派息与下行风险之比加一手，RC 以股息率排序。"
        )
    if resize.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。VA 仅在低波动时增加一手，VS 仅在高波动时减一手。"
            "VT 双向调整，VC 按固定持股比例调整。这四组均保留原持股。"
        )
    if structure.PULLBACK in report["decisions"]:
        choices = (
            "H 为八只补空位。PQ 等上升趋势中缩量回调或突破回踩，PW 仅限窗口可算，"
            "PM 取可算中与 PQ 同样数量的前排，PB 要求放量突破。"
            "PS 在放量滞涨且趋势与收盘走弱时卖出，PL 只看放量滞涨。"
        )
    if growth.NAME in report["decisions"]:
        choices = (
            "H 为八只补空位。GX 比较同财年的利润增速及经营改善，再为目标腾位。"
            "GO 卖成后仍用原序，GP 保留目标优先但只比较利润增速。"
        )
    with localcontext(prec=64):
        sector_tables = ()
        if industry:
            sector_tables = (
                "按当日标签汇总股票市值。重复日指同业持有至少两只股票，"
                "多出股票日累计每个行业超过一只的只数。未知行业计入同一组，未知户日为合计。",
                _table(
                    "组 行业数 有效行业数 重复日 多出股票日 未知户日".split(),
                    map(_industries, levels),
                ),
            )
        return "\n\n".join(
            (
                f"历史研究 · 60 日主设置 · {verdict}。仅供诊断，不得据此交易或晋级。",
                "old 为旧排序，B 为定期调仓，" + choices,
                "严格基础，20 个起点。按各组完成账户取中位数，最坏回撤单列。"
                "夏普缺值不计，不算改善。",
                _table(
                    "组 完成 累计% 年化% 回撤% 夏普 夏普户数 最坏% 换手倍数 交易摩擦元".split(),
                    map(_levels, levels),
                ),
                "只数按有仓日平均，有效只数为股票内权重平方和的倒数。"
                "占比以净值为分母，峰值取各户峰值的中位数。现金含预留，交易笔数为完成户合计。",
                _table(
                    "组 实持 有效 股票% 现金% 单股峰值% 行业峰值% 委托/成交/拒绝/未决".split(),
                    map(_exposure, levels),
                ),
                *sector_tables,
                "逐户配对后取中位数。各层依次列可比户数、累计差和回撤差（百分点）、夏普差。"
                "共同三升要求同一起点四层均改善。",
                _table(
                    "比较 严格基础 严格压力 补充基础 补充压力 共同三升/20 通过段/6".split(),
                    map(_paired, pairs),
                ),
                f"正文 SHA-256 `{report['body_sha256']}`",
                f"压缩包 SHA-256 `{report['packed_sha256']}`"
                if "packed_sha256" in report
                else "未保存压缩包。",
            )
        )
