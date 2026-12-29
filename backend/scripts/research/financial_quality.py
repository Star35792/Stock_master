"""Ex-post annual quality diagnostics for consolidated CNY statements.

Use exact integer fen for input checks and rational comparisons for the five flags.
Only display values are rounded. Cash coverage, year-end debt to assets and
annual revenue growth are independent diagnostics outside the five points.
"""

import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from typing import NamedTuple

from app.services.financial_sector import is_financial_industry

VERSION = "annual_quality_v3"
PRIMARY, SECONDARY = "hithink_finance", "eastmoney"
BALANCE = ("assets_total", "total_current_assets", "total_debt", "holder_equity_total")
LONG, SHORT = "total_non_current_liabilities", "total_current_liabilities"
# Equivalent current-liability totals recognized by the financial-factor service.
SHORT_KEYS = (SHORT, "current_liabilities", "current_liability", "current_liabilities_total")
SALES, CASH = "operating_income", "act_cash_flow_net"
NET, PRETAX, TAX = "net_profit", "profit_total", "income_tax_expense"
AMOUNT = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

# Positive list of reviewed SW industrial categories. New labels and conglomerates
# require a review before using industrial asset-turnover and leverage assumptions.
ORDINARY = frozenset("""
IT服务Ⅱ 一般零售 专业工程 专业服务 专业连锁Ⅱ 专用设备 个护用品 中药Ⅱ 乘用车
互联网电商 休闲食品 体育Ⅱ 元件 光伏设备 光学光电子 其他家电Ⅱ 其他电子Ⅱ 其他电源设备Ⅱ
养殖业 军工电子Ⅱ 农业综合Ⅱ 农产品加工 农化制品 冶钢原料 出版 动物保健Ⅱ 包装印刷
化妆品 化学制品 化学原料 化学纤维 医疗器械 医疗服务 医疗美容 医药商业 半导体 厨卫电器
商用车 地面兵装Ⅱ 基础建设 塑料 家居用品 家电零部件Ⅱ 小家电 小金属 工业金属 工程咨询服务Ⅱ
工程机械 广告营销 影视院线 房地产开发 房地产服务 房屋建设Ⅱ 摩托车及其他 教育 数字媒体
文娱用品 旅游及景区 旅游零售Ⅱ 普钢 服装家纺 林业Ⅱ 橡胶 水泥 汽车服务 汽车零部件
油服工程 油气开采Ⅱ 消费电子 渔业 游戏Ⅱ 炼化及贸易 焦炭Ⅱ 煤炭开采 照明设备Ⅱ 燃气Ⅱ
物流 特钢Ⅱ 环保设备Ⅱ 环境治理 玻璃玻纤 生物制品 电力 电子化学品Ⅱ 电机Ⅱ 电池 电网设备
电视广播Ⅱ 白色家电 白酒Ⅱ 种植业 纺织制造 能源金属 自动化设备 航天装备Ⅱ 航海装备Ⅱ
航空机场 航空装备Ⅱ 航运港口 装修建材 装修装饰Ⅱ 计算机设备 调味发酵品Ⅱ 贵金属 贸易Ⅱ
轨交设备Ⅱ 软件开发 通信服务 通信设备 通用设备 造纸 酒店餐饮 金属新材料 铁路公路
非白酒 非金属材料Ⅱ 风电设备 食品加工 饮料乳品 饰品 饲料 黑色家电
""".split())


def sector_problem(label: str | None) -> str | None:
    if is_financial_industry(label):
        return "financial_sector"
    if label not in ORDINARY:
        return "unverified_industry"
    return None


class Invalid(ValueError):
    """Report unusable evidence instead of assigning zero points."""


def _fen(value: object) -> int:
    if type(value) is str and len(value) <= 48 and AMOUNT.fullmatch(value):
        try:
            value = Decimal(value)
        except InvalidOperation as exc:
            raise Invalid("invalid_amount") from exc
    if type(value) is int:
        value = Decimal(value)
    if (
        type(value) is not Decimal or not value.is_finite()
        or not -18 <= value.as_tuple().exponent <= 24 or value.adjusted() > 24
    ):
        raise Invalid("invalid_amount")
    amount = Fraction(value) * 100
    if amount.denominator != 1:
        raise Invalid("fractional_fen")
    return amount.numerator


class Line(NamedTuple):
    value: int
    derived_from: str | None = None


def line(metrics: Mapping[str, object], field: str, *, peer: bool = False) -> Line:
    """Both legs of a difference must be on this one source / report / revision."""
    direct = metrics.get(field)
    if field == LONG:
        total = _fen(metrics.get("total_debt"))
        short = {k: _fen(metrics[k]) for k in SHORT_KEYS if metrics.get(k) is not None}
        if len(set(short.values())) > 1:
            raise Invalid("conflicting_current_liabilities")
        if direct is None and not short:
            raise Invalid(f"missing_{LONG}_or_{SHORT}")
        if short:
            name = next(iter(short))
            derived = total - short[name]
            if not 0 <= derived <= total:
                raise Invalid("invalid_liability_split")
            if direct is None:
                return Line(derived, f"total_debt-{name}")
            if derived != _fen(direct):
                raise Invalid("conflicting_liability_split")
        if not 0 <= _fen(direct) <= total:
            raise Invalid("invalid_long_liabilities")
    if field == NET:
        derived = _fen(metrics.get(PRETAX)) - _fen(metrics.get(TAX))
        if direct is None and peer:
            return Line(derived, f"{PRETAX}-{TAX}")
        if direct is None:
            raise Invalid(f"missing_{NET}")
        if abs(derived - _fen(direct)) > 1:
            raise Invalid("profit_identity")
    if direct is None:
        raise Invalid(f"missing_{field}")
    return Line(_fen(direct))


class Balance(NamedTuple):
    assets: int
    current: int
    debt: int
    equity: int

    def validate(self, metrics: Mapping[str, object]) -> None:
        if not 0 < self.current < self.assets or self.debt < 0 or self.equity <= 0:
            raise Invalid("invalid_balance")
        if abs(self.assets - self.debt - self.equity) > 1:
            raise Invalid("balance_identity")
        reported = metrics.get("non_current_nets_total")
        if reported is not None and abs(self.assets - self.current - _fen(reported)) > 1:
            raise Invalid("asset_split_identity")


def requirements(opening: bool, *, revenue_history: bool = False) -> dict[str, tuple[str, ...]]:
    """Opening revenue is needed for the trend, never for the five original flags."""
    income = (PRETAX, TAX, NET)
    return {
        "balance": BALANCE if opening else (*BALANCE, LONG),
        "income": income if opening and not revenue_history else (*income, SALES),
        "cash_flow": (CASH,),
    }


def normalize(
    metrics: Mapping[str, object], fields: tuple[str, ...], *, peer: bool
) -> tuple[dict, dict, dict]:
    """Validate lines independently. Never borrow a missing field from another report."""
    values, derived, gaps = {}, {}, {}
    for field in fields:
        try:
            value, rule = line(metrics, field, peer=peer)
            if field == SALES and value < 0:
                raise Invalid("negative_sales")
        except Invalid as error:
            gaps[field] = str(error)
            continue
        values[field] = value
        if rule:
            derived[field] = rule
    if "assets_total" in fields:
        if not values.keys() >= set(BALANCE):
            return {}, {}, gaps
        try:
            Balance(*(values[k] for k in BALANCE)).validate(metrics)
        except Invalid as error:
            return {}, {}, {**gaps, "balance": str(error)}
        if LONG in values:
            derived["non_current_assets"] = "assets_total-total_current_assets"
    return values, derived, gaps


type Cells = Mapping[int, Mapping[str, int]]


def _ratios(rows: Cells, year: int) -> dict[str, Fraction]:
    row, prev = rows[year], rows[year - 1]
    if not set(BALANCE) <= row.keys() & prev.keys():
        return {}
    start, end = (Balance(*(r[k] for k in BALANCE)) for r in (prev, row))
    values = {}
    if NET in row:
        values["roe"] = Fraction(2 * row[NET], start.equity + end.equity)
    if LONG in row:
        values["leverage"] = Fraction(row[LONG], end.assets - end.current)
    if SALES in row:
        values["current_turnover"] = Fraction(2 * row[SALES], start.current + end.current)
        values["total_turnover"] = Fraction(2 * row[SALES], start.assets + end.assets)
    return values


def _display(value: Fraction, quantum: str = "0.00000001") -> str:
    with localcontext(Context(prec=80, rounding=ROUND_HALF_UP)):
        number = Decimal(value.numerator) / Decimal(value.denominator)
        return format(number.quantize(Decimal(quantum)), "f")


def _year_end_debt_to_assets(rows: Cells, first: int) -> list[dict]:
    """Use only balances accepted by normalize. Each level stands on its own."""
    ratios, result = {}, []
    for year in range(first, first + 3):
        row = rows[year]
        if not set(BALANCE) <= row.keys():
            continue
        ratio = Fraction(row["total_debt"], row["assets_total"])
        prior = ratios.get(year - 1)
        result.append(dict(
            year=year, ratio=_display(ratio),
            change_from_prior_year_pp=None if prior is None else _display(100 * (ratio - prior)),
        ))
        ratios[year] = ratio
    return result


def _annual_revenue(rows: Cells, first: int, previous: dict, latest: dict) -> dict:
    """Compare adjacent annual statements without requiring a balance sheet for sales."""
    sales = {y: rows[y].get(SALES) for y in range(first, first + 3)}

    def blockers(start: int, end: int) -> list[dict]:
        issues = []
        for y in range(start, end + 1):
            if sales[y] is None or sales[y] < 0:
                issues.append(dict(year=y, reason="missing_or_invalid_operating_income"))
            elif y == start and sales[y] <= 0:
                issues.append(dict(year=y, reason="nonpositive_base_revenue"))
        return issues

    comparisons = []
    for y, ratios in ((first + 1, previous), (first + 2, latest)):
        issues = blockers(y - 1, y)
        comparisons.append(dict(
            prior_year=y - 1, year=y, roe=ratios.get("roe"), growth_blockers=issues,
            growth=None if issues else _display(Fraction(sales[y], sales[y - 1]) - 1),
        ))
    issues = blockers(first, first + 2)
    slope = cagr = None
    if not issues:
        start, middle, end = sales[first], sales[first + 1], sales[first + 2]
        # With intercept and t = 0, 1, 2, centered t is (-1, 0, 1), Sxx = 2.
        # The middle observation enters the mean, even though its slope weight is zero.
        slope = _display(Fraction(3 * (end - start), 2 * (start + middle + end)))
        with localcontext(Context(prec=80, rounding=ROUND_HALF_UP)):
            rate = (Decimal(end) / Decimal(start)).sqrt() - 1
            cagr = format(rate.quantize(Decimal("0.00000001")), "f")
    return dict(
        comparisons=comparisons, normalized_ols_slope_per_year=slope,
        cagr=cagr, trend_blockers=issues,
    )


def diagnostics(rows: Cells, first: int) -> dict:
    """A partial history may explain the individual quantities, never a total score."""
    previous, latest = (_ratios(rows, y) for y in (first + 1, first + 2))
    change = None
    if "roe" in previous.keys() & latest.keys():
        change = _display(100 * (latest["roe"] - previous["roe"]))
    old = {k: _display(v) for k, v in previous.items()}
    new = {k: _display(v) for k, v in latest.items()}
    return {
        "roe_change_pp": change,
        "previous": old,
        "latest": new,
        "annual_revenue": _annual_revenue(rows, first, old, new),
        "year_end_debt_to_assets": _year_end_debt_to_assets(rows, first),
        "cash_coverage": _cash_coverage(rows, first),
    }


def has_diagnostic(detail: dict) -> bool:
    """Explanations for blocked revenue windows alone are not observations."""
    return any(v for k, v in detail.items() if k != "annual_revenue") or any(
        item["growth"] is not None for item in detail["annual_revenue"]["comparisons"]
    )


def _cash_coverage(rows: Cells, first: int) -> dict | None:
    years = range(first, first + 3)
    if not all({NET, CASH} <= rows[y].keys() for y in years):
        return None
    profit = [rows[y][NET] for y in years]
    cash = sum(rows[y][CASH] for y in years)
    return {
        "net_profit_cny": _display(Fraction(sum(profit), 100), "0.01"),
        "operating_cash_cny": _display(Fraction(cash, 100), "0.01"),
        "status": ("nonpositive_profit" if min(profit) <= 0 else
                   "covered" if cash >= sum(profit) else "below_profit"),
    }


def _score(primary: Cells, secondary: Cells, first: int) -> dict | None:
    """Numerical checks only. Source independence cannot be established here."""
    if primary is secondary:
        raise Invalid("reused_primary")
    for y in range(first, first + 3):
        for fields in requirements(y == first).values():
            if any(k not in primary[y] or primary[y][k] != secondary[y].get(k) for k in fields):
                return None
    old, new = (_ratios(primary, y) for y in (first + 1, first + 2))
    flags = {
        "positive_roe": new["roe"] > 0,
        "improving_roe": new["roe"] > old["roe"],
        "decreasing_leverage": new["leverage"] < old["leverage"],
        "improving_current_turnover": new["current_turnover"] > old["current_turnover"],
        "improving_total_turnover": new["total_turnover"] > old["total_turnover"],
    }
    return {"points": sum(flags.values()), "flags": flags}
