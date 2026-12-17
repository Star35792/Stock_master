"""Report historical RankIC decay without writing profiles or factor gates."""

import argparse
import json
from datetime import date

from app.services.factor_decay import factor_decay_report
from scripts.research.monitor_dates import last_close


def markdown(report: dict) -> str:
    lines = [
        "# 因子衰减监控（仅研究）",
        f"截至 {report['requested_as_of']}，画像日上限 {report['nominal_profile_cutoff']}。"
        "按当前快照复算，缺价时收益可顺延，PB 有前视风险，未认证当时可得性。",
    ]
    if report["reason"]:
        lines.append(report["reason"])
    for item in report["factors"]:
        lines.extend(
            [
                "",
                f"## {item['factor_name']}@{item['factor_version']} · {item['status']}",
                f"画像日 {item.get('profile_date')}，滞后 {item.get('lag_sessions')} 个交易日，"
                f"方向 {item['direction']}，原因 {', '.join(item['reasons']) or '未触发预警'}。",
                "",
                "| 窗口 | 有效样本 | RankIC 均值 | IR | 正相关率 | 同方向比例 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for key in ("baseline", "rolling_60", "rolling_120"):
            if stats := item.get(key):
                metrics = [stats[k] for k in ("mean", "ir", "positive_rate", "aligned_rate")]
                cells = " | ".join("—" if v is None else f"{v:.5f}" for v in metrics)
                lines.append(f"| {key} | {stats['count']}/{stats['expected']} | {cells} |")
        lines.extend(["", "| 交易日 | RankIC1 |", "| --- | --- |"])
        lines.extend(f"| {r['trade_date']} | {r['rank_ic_1d']} |" for r in item["recent"])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factor-name")
    parser.add_argument("--factor-version")
    parser.add_argument("--direction", choices=["positive", "negative"])
    parser.add_argument("--as-of", type=date.fromisoformat, default=last_close())
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    args = parser.parse_args()
    if args.as_of > last_close():
        parser.error("--as-of must be at or before the latest closed day")
    if args.direction and not args.factor_name:
        parser.error("--direction requires --factor-name")
    report = factor_decay_report(
        args.as_of,
        args.factor_name,
        args.factor_version,
        {"positive": 1, "negative": -1}.get(args.direction),
    )
    if args.format == "markdown":
        print(markdown(report))
    else:
        print(json.dumps(report, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
