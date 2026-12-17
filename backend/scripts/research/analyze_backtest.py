"""Audit recorded fills and report fixed-path costs and industry attribution."""

import argparse
import json
from decimal import Decimal, InvalidOperation

from app.services.backtest_diagnostics import DEFAULT_PARTICIPATION
from app.services.return_attribution import analyze_run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--release-tag")
    parser.add_argument("--participation-cap", default=str(DEFAULT_PARTICIPATION))
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        report = analyze_run(args.run_id, Decimal(args.participation_cap), args.release_tag)
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))
    if args.summary:
        report["cost"].pop("groups", None)
        report["attribution"]["days"] = len(report["attribution"].pop("daily"))
    print(json.dumps(report, default=str))


if __name__ == "__main__":
    main()
