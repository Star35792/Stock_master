"""Compute a single historical stock industry and style cross-section."""

import argparse
import json
from datetime import date
from decimal import Decimal, InvalidOperation

from app.services.industry_monitoring import industry_report
from scripts.research.monitor_dates import last_close


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--threshold", default="0.8")
    parser.add_argument("--release-tag")
    args = parser.parse_args()
    if args.as_of > last_close():
        parser.error("as-of must be on a closed day")
    try:
        report = industry_report(args.as_of, Decimal(args.threshold), args.release_tag)
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
