"""Report backtest overfitting probability (PBO) for factor RankIC series.

Read-only: reads ``factor.factor_profile.rank_ic_1d`` via ``read_profiles`` and
prints a CSCV-PBO and/or block-bootstrap report to stdout.  Never writes a
profile, never flips a direction, never feeds a factor gate.
"""

from __future__ import annotations

import argparse
import json
from datetime import date

from app.repositories.research_monitoring import read_profiles
from app.services.backtest_overfit import (
    BOOTSTRAP_BLOCK_LEN,
    BOOTSTRAP_REPLICATES,
    DEFAULT_S_BLOCKS,
    METHOD,
    block_bootstrap_difference,
    cscv_pbo,
)
from scripts.research.monitor_dates import last_close


def _report_limitations() -> list[str]:
    return [
        "current_snapshot",
        "path_dependence_ignored",
        "rank_ic_not_tradeable_return",
        "bootstrap_block_len_assumption",
    ]


def _build_version_columns(
    groups: dict[tuple[str, str], list],
    calendar: list[date],
) -> list[list]:
    """One column per factor version, aligned on the common calendar.

    The repository calendar spans the whole market; each factor version only
    carries profiles on a subset of those days.  Align columns on the
    *intersection* of days that actually carry a value, so a version with a
    short history does not inflate the missing share.
    """
    by_identity: dict[tuple[str, str], dict[date, object]] = {}
    for identity, rows in groups.items():
        by_identity[identity] = {row.trade_date: row.rank_ic for row in rows}
    present = [set(m) for m in by_identity.values()]
    common_days = set.intersection(*present) if present else set()
    ordered_days = [day for day in calendar if day in common_days]
    if not ordered_days and by_identity:
        # No exact intersection: fall back to the union of present days so the
        # alignment check still reports a meaningful missing share.
        union_days = set.union(*(set(m) for m in by_identity.values()))
        ordered_days = [day for day in calendar if day in union_days]
    return [[by_identity[i].get(day) for day in ordered_days] for i in groups]


def _build_window_columns(
    groups: dict[tuple[str, str], list],
    calendar: list[date],
) -> list[list]:
    """One column per (name, version) identity; intended for per-window replay.

    When the caller has already partitioned one factor's profiles into distinct
    window identities (distinct versions), each identity becomes a column.
    """
    return _build_version_columns(groups, calendar)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factor-name")
    parser.add_argument("--factor-version")
    parser.add_argument(
        "--mode",
        choices=["versions", "window", "difference"],
        default="versions",
        help="versions: PBO across factor versions; window: PBO across window "
        "identities; difference: bootstrap challenger vs incumbent",
    )
    parser.add_argument("--challenger", help="challenger NAME@VERSION for --mode difference")
    parser.add_argument("--s-blocks", type=int, default=DEFAULT_S_BLOCKS)
    parser.add_argument("--block-len", type=int, default=BOOTSTRAP_BLOCK_LEN)
    parser.add_argument("--replicates", type=int, default=BOOTSTRAP_REPLICATES)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--as-of", type=date.fromisoformat, default=last_close())
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    args = parser.parse_args()

    if args.as_of > last_close():
        parser.error("--as-of must be at or before the latest closed day")
    if args.mode == "difference" and not (args.factor_name and args.challenger):
        parser.error("--mode difference requires --factor-name and --challenger")

    report: dict = {
        "method": METHOD,
        "research_only": True,
        "pit_verified": False,
        "source": "factor.factor_profile.rank_ic_1d",
        "requested_as_of": args.as_of,
        "mode": args.mode,
        "limitations": _report_limitations(),
    }

    if args.mode == "difference":
        challenger_name, _, challenger_version = args.challenger.partition("@")
        calendar_a, groups_a = read_profiles(args.as_of, args.factor_name, args.factor_version)
        calendar_b, groups_b = read_profiles(args.as_of, challenger_name, challenger_version)
        if not groups_a or not groups_b:
            report.update(status="insufficient_profiles", reason="missing_profile_for_diff")
        else:
            rows_a = next(iter(groups_a.values()))
            rows_b = next(iter(groups_b.values()))
            common = [day for day in calendar_a if day in set(calendar_b)]
            a_series = [
                next((r.rank_ic for r in rows_a if r.trade_date == day), None)
                for day in common
            ]
            b_series = [
                next((r.rank_ic for r in rows_b if r.trade_date == day), None)
                for day in common
            ]
            report.update(
                status="ok",
                challenger=args.challenger,
                incumbent=f"{args.factor_name}@{args.factor_version or ''}",
                result=block_bootstrap_difference(
                    a_series,
                    b_series,
                    block_len=args.block_len,
                    replicates=args.replicates,
                    seed=args.seed,
                ),
            )
    else:
        calendar, groups = read_profiles(args.as_of, args.factor_name, args.factor_version)
        if not groups:
            report.update(status="no_matching_profiles", reason="no_profiles")
        else:
            columns = (
                _build_window_columns(groups, calendar)
                if args.mode == "window"
                else _build_version_columns(groups, calendar)
            )
            if len(columns) < 2:
                report.update(
                    status="insufficient_columns",
                    reason="need_at_least_two_columns",
                )
            else:
                result = cscv_pbo(columns, s_blocks=args.s_blocks, seed=args.seed)
                report.update(status=result.get("status"), result=result)

    if args.format == "markdown":
        print(_markdown(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


def _markdown(report: dict) -> str:
    lines = [
        "# 回测过拟合概率诊断（仅研究）",
        f"截至 {report['requested_as_of']}，模式 {report['mode']}，"
        f"来源 {report['source']}。仅作置信度证据，不改变任何因子口径。",
        "",
    ]
    result = report.get("result") or {}
    if report.get("status") != "ok" and not result.get("status") == "ok":
        lines.append(f"状态：{report.get('status')}（{report.get('reason', '')}）")
        return "\n".join(lines)
    if "pbo" in result:
        lines.extend(
            [
                f"- PBO（回测过拟合概率）：**{result['pbo']}**",
                f"- 切块数 S={result['s_blocks']}，列数 {result['n_columns']}，"
                f"序列长 {result['series_length']}，评估组合数 {result['combinations_evaluated']}"
                f"（{'抽样' if result.get('sampled') else '全量'}）",
                f"- 训练集最优列在测试集相对排名的均值 {result['rank_mean']}、"
                f"标准差 {result['rank_sd']}",
            ]
        )
    else:
        lines.extend(
            [
                f"- 观察均值差：{result.get('observed_mean_diff')}",
                f"- 单尾 p 值：{result.get('p_value')}，"
                f"{'显著' if result.get('significant') else '不显著'}（α=0.05）",
                f"- 块长 {result.get('block_len')}，重采样 {result.get('replicates')} 次",
            ]
        )
    lines.extend(["", "局限：" + "；".join(report["limitations"])])
    return "\n".join(lines)


if __name__ == "__main__":
    main()
