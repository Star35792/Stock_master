"""Run the built-in value-investing screen against the real database.

The script registers the built-in strategy definition if it is missing (so
the locked margin of safety always comes from the catalog), runs the screen
and writes a JSON report plus a Markdown summary.

Run from ``backend``::

    .\\.venv\\Scripts\\python.exe -m scripts.research.screen_value_investing \\
        --output outputs/value_investing_20261109.json

``--as-of`` selects a completed trading day; it must be strictly before today
in Shanghai time.
Use ``--audit-only`` to read the registered definition and print the summary
without updating the catalog or publishing files.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

from app.services.value_investing_screen import ValueInvestingScreenService
from app.strategies.registry import register_all_strategy_definitions
from app.utils.duckdb_write_lock import duckdb_write_lock


def _report_paths(output: Path) -> tuple[Path, Path]:
    json_path = output
    markdown_path = output.with_suffix(".md")
    if json_path == markdown_path:
        raise ValueError("--output must not be a .md path")
    return json_path, markdown_path


def _stage_bytes(target: Path, content: bytes) -> Path:
    """Durably stage one complete file beside its target."""
    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        raise
    return temporary_path


def _fsync_directory(path: Path) -> None:
    """Persist directory entries where the platform exposes directory fsync."""
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _restore_markdown(path: Path, previous: bytes | None) -> None:
    if previous is None:
        path.unlink(missing_ok=True)
        return
    temporary = _stage_bytes(path, previous)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_report_files(
    json_path: Path,
    markdown_path: Path,
    *,
    json_text: str,
    markdown_text: str,
) -> None:
    """Publish complete report files without exposing truncated content.

    Both payloads are staged and synced before either target changes. Markdown
    is replaced first and JSON last, making the authoritative JSON report the
    commit point. A normal second-replace failure restores the old Markdown;
    two independent paths still cannot form a power-loss atomic transaction.
    """
    if json_path.parent.resolve() != markdown_path.parent.resolve():
        raise ValueError("report JSON and Markdown must share one directory")
    if json_path.resolve() == markdown_path.resolve():
        raise ValueError("report JSON and Markdown paths must be distinct")

    json_path.parent.mkdir(parents=True, exist_ok=True)
    staged: list[Path] = []
    try:
        staged_json = _stage_bytes(json_path, json_text.encode("utf-8"))
        staged.append(staged_json)
        staged_markdown = _stage_bytes(markdown_path, markdown_text.encode("utf-8"))
        staged.append(staged_markdown)

        previous_markdown = markdown_path.read_bytes() if markdown_path.exists() else None
        os.replace(staged_markdown, markdown_path)
        staged.remove(staged_markdown)
        try:
            os.replace(staged_json, json_path)
            staged.remove(staged_json)
        except BaseException:
            _restore_markdown(markdown_path, previous_markdown)
            raise
        _fsync_directory(json_path.parent)
    finally:
        for temporary in staged:
            temporary.unlink(missing_ok=True)


def _ensure_registered() -> None:
    """Make sure the strategy catalog holds the built-in definition.

    The registration writes to the control plane, so the engine must release
    the DuckDB file before the screen attaches it again as a warm-layer
    control plane; otherwise DuckDB refuses the second handle.
    """
    # Importing the ORM opens the control database. Keep the read-only
    # path free to attach that file through the warm-layer connection.
    from app.database.session import SessionLocal, engine, initialize_database

    initialize_database()
    with duckdb_write_lock("data/duckdb_write.lock", timeout_seconds=30.0):
        with SessionLocal() as db:
            register_all_strategy_definitions(db)
            db.commit()
    engine.dispose()


def _format_money(value: object) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.4f}"
    except (TypeError, ValueError):
        return str(value)


def _format_percent(value: object) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _format_ratio(value: object) -> str:
    """Format a Decimal ratio (0.08) as a percentage."""
    if value is None:
        return "-"
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return str(value)


def _quality_markdown(report: dict) -> list[str]:
    """The business-quality section: coverage, gate and the cost of the gate."""
    profile = report.get("quality_profile") or {}
    params = report.get("params") or {}
    lines = [
        "",
        "## 企业质地体检",
        "",
        f"- 质地硬闸门：3 年年化 ROE ≥ {_format_ratio(params.get('min_roe_3y'))}"
        + ("（未启用）" if params.get("min_roe_3y") is None else ""),
        f"- 3 年年化 ROE 口径：{profile.get('roe_formula', '')}",
        "",
        "### 六个企业研究维度的覆盖状态",
        "",
        "| 维度 | 覆盖 | 是否硬闸门 | 用到的字段 | 说明 |",
        "|---|---|---|---|---|",
    ]
    status_label = {"covered": "有数据", "proxy": "仅代理", "unavailable": "无数据"}
    for dimension in profile.get("dimensions", []):
        fields = "、".join(f"`{name}`" for name in dimension.get("fields") or [])
        lines.append(
            f"| {dimension.get('label')} | {status_label.get(dimension.get('status'), '-')} "
            f"| {'是' if dimension.get('gate') else '否'} | {fields or '-'} "
            f"| {dimension.get('note')} |"
        )
    lines += ["", f"> {profile.get('disclaimer', '')}", ""]
    return lines


def _price_only_markdown(report: dict) -> list[str]:
    """What the price gate alone would have produced, and what the gate cost."""
    price_only = report.get("price_gate_only") or {}
    removed = price_only.get("removed_by_quality_gate") or []
    lines = [
        "",
        "## 质地对照（仅关闭 ROE 和成长条件，保留价值陷阱检查）",
        "",
        f"- 关闭质地条件后达标：{price_only.get('qualified_count', 0)} 只",
        f"- 施加企业质地闸门后达标：{report.get('qualified_count', 0)} 只",
        f"- 被质地闸门剔除：{len(removed)} 只"
        + (f" —— {'、'.join(removed)}" if removed else ""),
        "",
        "| 代码 | 名称 | 行业 | 3 年年化 ROE | 收盘价 | 历史倍数保守锚 | 买入成本上限 |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    by_symbol = {row["symbol"]: row for row in report.get("rows", [])}
    for symbol in removed:
        row = by_symbol.get(symbol) or {}
        metrics = row.get("metrics") or {}
        quality = metrics.get("quality") or {}
        valuation = row.get("valuation") or {}
        lines.append(
            f"| {symbol} | {row.get('name') or '-'} | {row.get('industry') or '-'} "
            f"| {_format_ratio(quality.get('roe_3y'))} "
            f"| {_format_money(metrics.get('close'))} "
            f"| {_format_money(valuation.get('v_low'))} "
            f"| {_format_money(valuation.get('buy_cost_ceiling'))} |"
        )
    if not removed:
        lines.append("| - | - | - | - | - | - | - |")
    return lines


def _trend_markdown(report: dict) -> list[str]:
    """The value-trap section: what the gate is, what it removed."""
    params = report.get("params") or {}
    removed = report.get("value_trap_removed_symbols") or []
    lines = [
        "",
        "## 价值陷阱闸门",
        "",
        "> 低 PE 不等于便宜：营收连跌、净利连跌、资产负债率上行三者任一命中，"
        "即判为「便宜是因为生意本身在失去价值」。",
        "",
        f"- 连续下滑阈值：{params.get('decline_streak_years')} 年"
        + ("（未启用）" if params.get("decline_streak_years") is None else ""),
        f"- 资产负债率上升上限：{_format_ratio(params.get('max_debt_ratio_rise_3y'))}"
        + ("（未启用）" if params.get("max_debt_ratio_rise_3y") is None else ""),
        f"- 命中陷阱闸门的标的：{report.get('value_trap_removed_count', 0)} 只",
        "",
    ]
    reason_counts = report.get("reason_counts") or {}
    lines += [
        "| 陷阱信号 | 证券数 |",
        "|---|---:|",
    ]
    for code, label in (
        ("net_profit_declining", "归母净利连年下滑"),
        ("revenue_declining", "营收连年下滑"),
        ("leverage_rising", "资产负债率上行"),
        ("trend_window_incomplete", "趋势窗口不完整（证据缺失，阻断）"),
        ("decline_streak_missing", "连跌证据缺失（阻断）"),
        ("debt_ratio_change_missing", "负债率变化缺失（阻断）"),
    ):
        lines.append(f"| {label} | {reason_counts.get(code, 0)} |")
    if removed:
        preview = "、".join(removed[:20])
        more = f" 等 {len(removed)} 只" if len(removed) > 20 else ""
        lines += ["", f"被剔除标的（部分）：{preview}{more}"]
    audit = report.get("growth_path_audit")
    if audit:
        lines += [
            "",
            "## 成长路径贡献",
            "",
            f"- 成长达标且 ROE 偏低或缺失 {report['growth_path_count']} 只，"
            f"其中 ROE 缺失 {audit['missing_roe_count']} 只。",
            f"- 证据阻断 {audit['blocked_count']} 只，条件排除 {audit['excluded_count']} 只，"
            f"通过全部闸门新增 {audit['qualified_count']} 只。",
            f"- 新增达标中进入优先名单 {audit['shortlist_count']} 只，"
            f"治理否决后保留 {audit['active_shortlist_count']} 只。",
            f"- 候选中满足折价条件 {audit['margin_met_count']} 只，"
            f"PE 超限 {audit['pe_above_ceiling_count']} 只，"
            f"仅因 PE 超限被排除 {audit['pe_only_count']} 只。折价与 PE 统计可重叠。",
        ]
    return lines


def _veto_markdown(report: dict) -> list[str]:
    """The governance-veto section: which passing names a human rejected."""
    vetoes = report.get("governance_vetoes") or []
    if not vetoes:
        return []
    lines = [
        "",
        "## 人工治理否决",
        "",
        "> 以下标的通过了全部量化闸门，但基于管理层 / 治理事件的公开证据被人工否决，"
        "移出优先研究名单。否决是研究判断而非量化闸门，带证据可审计、可撤销。",
        "",
        "| 代码 | 名称 | 否决理由 | 否决日期 |",
        "|---|---|---|---|",
    ]
    for row in vetoes:
        veto = row.get("governance_veto") or {}
        lines.append(
            f"| {row['symbol']} | {row.get('name') or veto.get('name') or '-'} | "
            f"{veto.get('reason') or '-'} | {veto.get('vetoed_at') or '-'} |"
        )
    for row in vetoes:
        veto = row.get("governance_veto") or {}
        heading = f"### {row['symbol']} {row.get('name') or veto.get('name') or ''}".rstrip()
        lines += ["", heading, "", f"- **事件**：{veto.get('event') or '-'}"]
        evidence = veto.get("evidence") or []
        if evidence:
            lines.append("- **证据来源**：")
            for url in evidence:
                lines.append(f"  - {url}")
    return lines


def _review_rows(report: dict, extra_symbols: list[str]) -> dict:
    """Include the quantitative shortlist before veto and any explicit watch names."""
    symbols = [row["symbol"] for row in report.get("shortlist", [])]
    by_symbol = {row["symbol"]: row for row in report.get("rows", [])}
    vetoed = {row["symbol"] for row in report.get("governance_vetoes", [])}
    latest_period = report.get("quarterly_review", {}).get("latest_period_end")
    reviews = {}
    for symbol in dict.fromkeys([*symbols, *extra_symbols]):
        row = by_symbol.get(symbol)
        if row is None:
            reviews[symbol] = {"status": "outside_universe"}
            continue
        profit = row["metrics"]["quarterly_profit"]
        reviews[symbol] = {
            "status": row["status"],
            "reason_codes": row["reason_codes"],
            "vetoed_in_report": symbol in vetoed,
            "valuation_as_of": row["metrics"]["valuation_as_of"],
            "quarterly_profit": profit,
            "older_than_latest_period": (
                profit["period_end"] < latest_period if profit and latest_period else None
            ),
        }
    return reviews


def _profit_markdown(report: dict) -> list[str]:
    lines = [
        "", "## 归母净利复核", "",
        "以下为治理否决前的优先名单。单季由本期和上一季累计值相减得到，"
        "一季度直接取累计值。同比下降只提示复核，不改变入选或否决结果。", "",
        "| 代码 | 估值日期 | 报告期 | 累计同比 | 单季同比 | 提示 |",
        "|---|---|---|---:|---:|---|",
    ]
    for symbol, row in _review_rows(report, []).items():
        profit = row["quarterly_profit"]
        warnings = []
        rates = []
        for key, label in (("cumulative", "累计"), ("quarter", "单季")):
            comparison = profit[key] if profit else {}
            rates.append(_format_ratio(comparison.get("yoy")))
            if comparison.get("declined"):
                warnings.append(label + "下降")
            if comparison.get("reason") == "nonpositive_base":
                warnings.append(label + "基数非正")
            elif comparison.get("declined") is None:
                warnings.append(label + "缺证据")
        if row["vetoed_in_report"]:
            warnings.append("治理否决")
        if row["older_than_latest_period"]:
            warnings.append("报告期早于全池最新期")
        lines.append(
            f"| {symbol} | {row['valuation_as_of'] or '-'} | "
            f"{profit['period_end'] if profit else '-'} | {rates[0]} | {rates[1]} | "
            f"{'、'.join(warnings) or '-'} |"
        )
    return lines if report.get("shortlist") else []


def _summary_markdown(report: dict) -> str:
    freshness = report.get("price_freshness") or {}
    warnings = []
    if freshness.get("status") == "stale":
        warnings.append(
            f"> **行情滞后**。应有行情日 {freshness['expected_trade_date']}，"
            f"实际使用 {report['target_trade_date']}。"
        )
    elif freshness.get("status") in {"unknown", "future"}:
        warnings.append("> **行情时点待核查**。交易日历无法确认本次行情为最近已完成交易日。")
    if report["coverage"].get("valuation_older_count"):
        warnings.append(
            f"> {report['coverage']['valuation_older_count']} 只股票的估值与股本快照早于行情日。"
        )
    if report["coverage"].get("valuation_missing_count"):
        warnings.append(f"> {report['coverage']['valuation_missing_count']} 只股票缺估值快照。")
    lines = [
        "# 价值投资安全边际选股报告",
        "",
        *warnings,
        f"- 策略：`{report['strategy']}@{report['strategy_version']}`"
        f"（内核 `{report.get('kernel_version')}`）",
        f"- 锁定安全边际：`{report['required_margin']}`",
        f"- 行情交易日：{report['target_trade_date']}",
        f"- 人工治理判断日：{report.get('governance_as_of', '-')}",
        f"- 估值分布窗口：{report['coverage']['valuation_window_start']} ~ "
        f"{report['coverage']['valuation_window_end']}",
        f"- 年报期：{'、'.join(report['coverage']['annual_periods'])}",
        f"- 股票池：{report['universe_count']}；达标：{report['qualified_count']}；"
        f"{'治理否决：' + str(report['vetoed_count']) + '；' if report.get('vetoed_count') else ''}"
        f"优先研究名单：{report.get('active_shortlist_count', report['shortlist_count'])}；"
        f"递延：{report.get('active_deferred_count', report['deferred_count'])}",
        "",
        "> 本报告为只读研究输出，不产生权重、订单或收益承诺；"
        "`research_only=true / pit_verified=false / execution_eligible=false`。",
        "",
        "## 优先研究名单",
        "",
        "| # | 代码 | 名称 | 行业 | 收盘价 | PE | PB | 历史倍数保守锚 V_low | "
        "买入成本上限 | 安全边际 | 3 年年化 ROE | 3 年营收 CAGR | 3 年净利 CAGR | 准入路径 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in report.get("active_shortlist", report["shortlist"]):
        metrics = row["metrics"]
        valuation = row["valuation"]
        quality = metrics.get("quality") or {}
        trend = metrics.get("trend") or {}
        margin = valuation.get("gross_margin")
        margin_text = f"{float(margin) * 100:.1f}%" if margin is not None else "-"
        growth_path = metrics.get("growth_path")
        roe = quality.get("roe_3y")
        min_roe = metrics.get("min_roe_3y")
        roe_ok = (
            roe is not None and min_roe is not None and roe >= min_roe
        )
        growth_ok = growth_path == "qualified"
        if roe_ok and growth_ok:
            path = "ROE + 成长双路径"
        elif roe_ok:
            path = "ROE 路径"
        elif growth_ok:
            path = "成长路径"
        else:
            path = "-"
        lines.append(
            f"| {row['rank']} | {row['symbol']} | {row.get('name') or '-'} | "
            f"{row.get('industry') or '-'} | {_format_money(metrics.get('close'))} | "
            f"{_format_money(metrics.get('pe_current'))} | "
            f"{_format_money(metrics.get('pb_current'))} | "
            f"{_format_money(valuation.get('v_low'))} | "
            f"{_format_money(valuation.get('buy_cost_ceiling'))} | {margin_text} | "
            f"{_format_ratio(quality.get('roe_3y'))} | "
            f"{_format_ratio(trend.get('revenue_cagr_3y'))} | "
            f"{_format_ratio(trend.get('net_profit_cagr_3y'))} | {path} |"
        )
    if not report.get("active_shortlist", report["shortlist"]):
        lines.append(
            "| - | - | - | - | - | - | - | - | - | 治理后优先名单为空 | - | - | - | - |"
        )

    lines += _profit_markdown(report)
    lines += _veto_markdown(report)

    lines += [
        "",
        "## 递延（达标但未进入研究容量）",
        "",
        "| # | 代码 | 名称 | 行业 | 收盘价 | 历史倍数保守锚 | 买入成本上限 |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    for row in report.get("active_deferred", report["deferred"]):
        metrics = row["metrics"]
        valuation = row["valuation"]
        lines.append(
            f"| {row['rank']} | {row['symbol']} | {row.get('name') or '-'} | "
            f"{row.get('industry') or '-'} | {_format_money(metrics.get('close'))} | "
            f"{_format_money(valuation.get('v_low'))} | "
            f"{_format_money(valuation.get('buy_cost_ceiling'))} |"
        )
    if not report.get("active_deferred", report["deferred"]):
        lines.append("| - | - | - | - | - | - | - |")

    lines += _quality_markdown(report)
    lines += _trend_markdown(report)
    lines += _price_only_markdown(report)

    lines += [
        "",
        "## 未通过原因统计",
        "",
        "| 原因 | 证券数 |",
        "|---|---:|",
    ]
    for code, count in sorted(
        report["reason_counts"].items(), key=lambda item: (-item[1], item[0])
    ):
        lines.append(f"| `{code}` | {count} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="Completed trading day (ISO). Defaults to the latest one before today.",
    )
    mode = parser.add_mutually_exclusive_group()
    parser.add_argument(
        "--review-symbol", action="append", default=[], type=str.upper,
        help="Include a symbol in the console review even if excluded. Repeat for more symbols.",
    )
    mode.add_argument(
        "--audit-only",
        action="store_true",
        help="Read the existing catalog and print a summary without writing files or registering.",
    )
    mode.add_argument(
        "--output",
        type=Path,
        default=Path("outputs/value_investing_latest.json"),
        help="JSON report path; a Markdown summary is written next to it.",
    )
    args = parser.parse_args(argv)
    json_path, markdown_path = _report_paths(args.output)

    if not args.audit_only:
        _ensure_registered()
    report = ValueInvestingScreenService().run(as_of=args.as_of)

    if not args.audit_only:
        _publish_report_files(
            json_path,
            markdown_path,
            json_text=json.dumps(report, ensure_ascii=False, indent=2, default=str),
            markdown_text=_summary_markdown(report),
        )

    print(
        json.dumps(
            {
                "strategy": report["strategy"],
                "strategy_version": report["strategy_version"],
                "kernel_version": report.get("kernel_version"),
                "required_margin": report["required_margin"],
                "target_trade_date": report["target_trade_date"],
                "coverage": report.get("coverage"),
                "price_freshness": report.get("price_freshness"),
                "quarterly_review": report.get("quarterly_review"),
                "review": _review_rows(report, args.review_symbol),
                "governance_as_of": report.get("governance_as_of"),
                "research_only": report.get("research_only"),
                "pit_verified": report.get("pit_verified"),
                "execution_eligible": report.get("execution_eligible"),
                "universe_count": report["universe_count"],
                "blocked_count": report.get("blocked_count"),
                "excluded_count": report.get("excluded_count"),
                "qualified_count": report["qualified_count"],
                "shortlist_count": report["shortlist_count"],
                "active_shortlist_count": report.get(
                    "active_shortlist_count", report["shortlist_count"]
                ),
                "vetoed_count": report.get("vetoed_count", 0),
                "active_shortlist_symbols": [
                    row["symbol"]
                    for row in report.get("active_shortlist", report.get("shortlist", []))
                ],
                "qualified_symbols": report["qualified_symbols"],
                "growth_path_count": report.get("growth_path_count"),
                "growth_path_audit": report.get("growth_path_audit"),
                "min_roe_3y": report.get("params", {}).get("min_roe_3y"),
                "price_gate_only_count": report.get("price_gate_only", {}).get(
                    "qualified_count"
                ),
                "removed_by_quality_gate": report.get("price_gate_only", {}).get(
                    "removed_by_quality_gate"
                ),
                "snapshot_hash": report["snapshot_hash"],
                "output": None if args.audit_only else str(json_path),
                "markdown": None if args.audit_only else str(markdown_path),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
