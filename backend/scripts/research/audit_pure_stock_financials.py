"""Read-only annual earnings and cash-flow evidence for a dated stock shortlist.

Use audit(day)["passed"] to intersect a separately verified same-day universe.
Only board codes are checked here. No prices, listing status, trades or PIT claims.
"""

import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, Inexact, localcontext
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from statistics import median

import duckdb

from app.market.stock_board import StockBoard, stock_board
from app.repositories.fundamental.revision import statement_content_hash
from app.services.financial_sector import is_financial_industry

VERSION = "pure_stock_annual_visibility_v1"
DAYS = (date(2026, 10, 30), date(2026, 12, 25))
CONFIG = {"threads": 1, "memory_limit": "192MB", "max_temp_directory_size": "0B"}
BOARDS = (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
INCOME = ("parent_holder_net_profit", "net_profit", "basic_eps")
OPERATING_CASH = "act_cash_flow_net"

# Only reviewed ordinary business labels in the local SW history. Unresolved codes,
# conglomerates (综合Ⅱ), unknown and newly introduced labels need separate review.
ORDINARY = frozenset("""
IT服务Ⅱ 一般零售 专业工程 专业服务 专业连锁Ⅱ 专用设备 个护用品 中药Ⅱ 乘用车
互联网电商 休闲食品 体育Ⅱ 元件 光伏设备 光学光电子 其他家电Ⅱ 其他电子Ⅱ
其他电源设备Ⅱ 养殖业 军工电子Ⅱ 农业综合Ⅱ 农产品加工 农化制品 冶钢原料 出版
动物保健Ⅱ 包装印刷 化妆品 化学制品 化学制药 化学原料 化学纤维 医疗器械 医疗服务
医疗美容 医药商业 半导体 厨卫电器 商用车 地面兵装Ⅱ 基础建设 塑料 家居用品
家电零部件Ⅱ 小家电 小金属 工业金属 工程咨询服务Ⅱ 工程机械 广告营销 影视院线
房地产开发 房地产服务 房屋建设Ⅱ 摩托车及其他 教育 数字媒体 文娱用品 旅游及景区
旅游零售Ⅱ 普钢 服装家纺 林业Ⅱ 橡胶 水泥 汽车服务 汽车零部件 油服工程 油气开采Ⅱ
消费电子 渔业 游戏Ⅱ 炼化及贸易 焦炭Ⅱ 煤炭开采 照明设备Ⅱ 燃气Ⅱ 物流 特钢Ⅱ
环保设备Ⅱ 环境治理 玻璃玻纤 生物制品 电力 电子化学品Ⅱ 电机Ⅱ 电池 电网设备
电视广播Ⅱ 白色家电 白酒Ⅱ 种植业 纺织制造 能源金属 自动化设备 航天装备Ⅱ 航海装备Ⅱ
航空机场 航空装备Ⅱ 航运港口 装修建材 装修装饰Ⅱ 计算机设备 调味发酵品Ⅱ 贵金属
贸易Ⅱ 轨交设备Ⅱ 软件开发 通信服务 通信设备 通用设备 造纸 酒店餐饮 金属新材料
铁路公路 非白酒 非金属材料Ⅱ 风电设备 食品加工 饮料乳品 饰品 饲料 黑色家电
""".split())


def _encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"),
    ).encode()


def _industries(db, day):
    """Half-open economic membership, with both local timestamps before the close date."""
    records = defaultdict(list)
    rows = db.execute("""
        SELECT symbol, industry, source_name, effective_from, effective_to,
               created_at AT TIME ZONE 'Asia/Shanghai' AS first_seen,
               updated_at AT TIME ZONE 'Asia/Shanghai' AS last_change
        FROM market.security_industry_history
        WHERE effective_from <= ? AND (effective_to IS NULL OR ? < effective_to)
          AND first_seen::DATE < ? AND last_change::DATE < ?
        ORDER BY ALL
    """, [day] * 4).fetchall()
    for symbol, label, source, start, end, seen, changed in rows:
        records[symbol].append(dict(
            name=label, source=source, start=start, end=end, seen=seen, changed=changed,
        ))
    return records, sha256(_encode(rows)).hexdigest()


def _sector(records):
    if not records:
        return "no_visible_industry"
    if len(records) != 1:
        return "overlapping_industries"
    row = records[0]
    if row["source"] != "sw_industry_history" or row["changed"] < row["seen"]:
        return "unverified_industry"
    if is_financial_industry(row["name"]):
        return "financial"
    return "ordinary" if row["name"] in ORDINARY else "unmapped_industry"


def _visible(db, day):
    # Filter before version selection, so later corrections never mask earlier evidence.
    cursor = db.execute("""
        SELECT symbol, fiscal_year, statement_type, revision_no, period_end, report_date,
               created_at AT TIME ZONE 'Asia/Shanghai' AS first_seen,
               updated_at AT TIME ZONE 'Asia/Shanghai' AS last_change,
               source_name, batch_id, currency, row_hash, metrics
        FROM fundamental.financial_statement_revision
        WHERE period='annual' AND fiscal_period='FY' AND fiscal_year BETWEEN ? AND ?
          AND statement_type IN ('income','cash_flow')
          AND report_date < ? AND first_seen::DATE < ? AND last_change::DATE < ?
        ORDER BY symbol, fiscal_year, statement_type, revision_no DESC
    """, [day.year-3, day.year-1, day, day, day])
    for chunk in iter(lambda: cursor.fetchmany(256), []):
        yield from chunk


def _report(row):
    _, year, kind, version, end, announced, seen, changed, source, batch, ccy, digest, raw = row
    if (
        not version or version < 1 or end != date(year, 12, 31)
        or not end < announced <= seen.date() or changed != seen
        or source != "hithink_finance" or not batch or batch < 1 or ccy != "CNY" or not raw
    ):
        return None
    # Reuse the ingest contract only for the legacy content hash. Parse the original
    # numeric tokens separately as Decimal for every business comparison.
    if digest != statement_content_hash(dict(
        period_end=end, report_date=announced, currency=ccy, metrics=json.loads(raw),
    )):
        raise ValueError("annual statement content does not match its revision hash")
    metrics = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    if not isinstance(metrics, dict):
        return None
    keys = INCOME if kind == "income" else (OPERATING_CASH,)
    values = {k: metrics.get(k) for k in keys}
    return dict(
        revision=version, period_end=end, reported=announced, seen=seen,
        source=source, batch_id=batch, row_hash=digest, **values,
    )


def _annual(rows, years, versions, fingerprint):
    reports = {}
    valid = True
    for (_, year, kind), group in groupby(rows, key=lambda r: r[:3]):
        latest = next(group)
        if any(other[3] == latest[3] for other in group):
            raise ValueError("ambiguous latest annual statement")
        fingerprint.update(_encode(latest[:-1]) + b"\n")
        report = _report(latest)
        if report is None:
            valid = False
            continue
        versions[report["revision"]] += 1
        reports[year, kind] = report
    if not valid:
        return "unverified_revision", None
    if len(reports) != 2 * len(years):
        return "incomplete_years", None
    annual = [dict(income=reports[y, "income"], cash_flow=reports[y, "cash_flow"]) for y in years]
    for entry in annual:
        values = [entry["income"][k] for k in INCOME] + [entry["cash_flow"][OPERATING_CASH]]
        if not all(isinstance(v, Decimal) and v.is_finite() for v in values):
            return "incomplete_metrics", None
    return "complete", annual


def _quality(annual):
    if any(row["income"][k] <= 0 for row in annual for k in INCOME):
        return "nonpositive_earnings", None
    with localcontext(prec=48) as ctx:
        ctx.traps[Inexact] = True
        profit = sum(row["income"]["net_profit"] for row in annual)
        cash = sum(row["cash_flow"][OPERATING_CASH] for row in annual)
    if cash < profit:
        return "cash_below_profit", None
    return "passed", dict(
        total_net_profit=profit, total_operating_cash=cash,
        median_eps=median(row["income"]["basic_eps"] for row in annual),
    )


def _audit(db, day):
    if type(day) is not date:
        raise TypeError("expected a local signal date")
    sessions = db.execute("""
        SELECT exchange, is_open FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND trade_date = ? ORDER BY exchange
    """, [day]).fetchall()
    if sessions != [("SH", True), ("SZ", True)]:
        raise ValueError("expected one open session in each market")
    years = tuple(range(day.year - 3, day.year))
    industries, industry_hash = _industries(db, day)
    fingerprint = sha256()
    versions, reports, sectors, quality = Counter(), Counter(), Counter(), Counter()
    passed = {}
    observed = 0
    for symbol, rows in groupby(_visible(db, day), key=lambda r: r[0]):
        observed += 1
        if not symbol or symbol != symbol.upper() or stock_board(symbol) not in BOARDS:
            continue
        status, annual = _annual(rows, years, versions, fingerprint)
        reports[status] += 1
        if not annual:
            continue
        labels = industries.get(symbol, ())
        sector = _sector(labels)
        sectors[sector] += 1
        if sector != "ordinary":
            continue
        reason, values = _quality(annual)
        quality[reason] += 1
        if values:
            passed[symbol] = dict(industry=labels[0], annual=annual, **values)
    if (
        reports["complete"] != sectors.total() or sectors["ordinary"] != quality.total()
        or quality["passed"] != len(passed)
    ):
        raise ValueError("unreconciled statement coverage")
    return dict(
        version=VERSION, as_of=day, years=years, research_only=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False, automatic_promotion=False,
        scope="visible_annual_statements_by_main_board_code_only",
        coverage=dict(
            symbols_with_visible_reports=observed, main_board_codes=reports.total(),
            versions=dict(versions), reports=dict(reports), industry=dict(sectors),
            quality=dict(quality), passed=len(passed),
        ),
        revisions_sha256=fingerprint.hexdigest(), industries_sha256=industry_hash,
        passed_sha256=sha256(_encode(passed)).hexdigest(), passed=passed,
    )


def audit(day: date) -> dict:
    """Return local evidence only, never reuse a later day's passed set for an earlier day."""
    path = Path("data/stock_master.duckdb")
    if not path.is_file():
        raise FileNotFoundError("run from backend with the existing control database")
    with duckdb.connect(str(path), read_only=True, config=CONFIG) as db:
        return _audit(db, day)


if __name__ == "__main__":
    for session in DAYS:
        result = audit(session)
        result.pop("passed")
        print(_encode(result).decode())
