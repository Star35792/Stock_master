"""Report concentration, exposure, correlations and daily loss risk, read only."""

import argparse
import json
from datetime import date
from decimal import Decimal, InvalidOperation

from app.services.portfolio_monitoring import Allocation, portfolio_report, stored_allocation
from scripts.research.monitor_dates import last_close


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan-id", type=int)
    group.add_argument("--paper-snapshot-id", type=int)
    group.add_argument("--weight", action="append", metavar="SYMBOL=WEIGHT")
    parser.add_argument("--cash", type=str)
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--release-tag")
    parser.add_argument("--max-industry-weight")
    args = parser.parse_args()
    try:
        if args.weight:
            if not args.as_of or args.cash is None:
                parser.error("synthetic weights require --cash and --as-of")
            weights = {}
            for pair in args.weight:
                symbol, value = pair.split("=", 1)
                if symbol in weights:
                    parser.error("duplicate symbol")
                weights[symbol] = Decimal(value)
            allocation = Allocation("synthetic", None, args.as_of, weights, Decimal(args.cash))
        else:
            if args.cash is not None or args.as_of:
                parser.error("stored inputs bind their own date and cash")
            if args.plan_id is not None:
                allocation = stored_allocation("plan", args.plan_id)
            else:
                allocation = stored_allocation("paper_snapshot", args.paper_snapshot_id)
        if allocation.as_of > last_close():
            parser.error("valuation must be on a closed day")
        limit = Decimal(args.max_industry_weight) if args.max_industry_weight else None
        report = portfolio_report(allocation, args.release_tag, limit)
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))
    print(json.dumps(report, default=str))


if __name__ == "__main__":
    main()
