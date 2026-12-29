"""Read a single A-share close from the local trusted market. No database writes."""

import argparse
import json
from datetime import date

import duckdb

from app.services.price_volume_structure import inspect_close


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True, help="A 股代码，例如 600036.SH")
    parser.add_argument("--trade-date", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    args = parser.parse_args()
    try:
        snapshot = inspect_close(args.symbol, args.trade_date)
    except (ValueError, LookupError, OSError, duckdb.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(snapshot, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
