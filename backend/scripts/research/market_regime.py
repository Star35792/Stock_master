"""Report daily stock market regimes from a warm release and the control tail."""

import argparse
import json
from datetime import date

from app.services.market_regime import DIMENSIONS, market_regime_report
from scripts.research.monitor_dates import last_close


def table(report: dict) -> str:
    lines = [
        f"release={report['warm_release']} requested_end={report['requested_end']} "
        f"last_market_date={report['last_market_date']} "
        f"last_classified_date={report['last_classified_date']}",
        f"research only, stock/none, {report['turnover_proxy']}",
        "trade_date   stocks  liquidity  disagreement  breadth  regime/status",
    ]
    if report["reason"]:
        lines.append(report["reason"])
    for row in report["series"]:
        values = [row["dimensions"][k]["score"] for k in DIMENSIONS]
        cells = ["-" if v is None else f"{v:.4f}" for v in values]
        lines.append(
            f"{row['trade_date']} {row['market']['stocks']:>8} {cells[0]:>10} "
            f"{cells[1]:>13} {cells[2]:>8}  {row['regime'] or row['status']}"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat, default=last_close())
    parser.add_argument("--release-tag")
    parser.add_argument("--format", choices=["json", "table"], default="json")
    args = parser.parse_args()
    if args.end_date > last_close() or args.start_date and args.start_date > args.end_date:
        parser.error("require start-date <= end-date <= latest closed day")
    report = market_regime_report(args.start_date, args.end_date, args.release_tag)
    if args.format == "table":
        print(table(report))
    else:
        print(json.dumps(report, default=str))


if __name__ == "__main__":
    main()
