"""Read-only quarterly statement coverage audit. No scores are published or exported."""

import argparse
import json
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256

from app.repositories.warm_layer import WarmLayerStore
from app.services.financial_factors import (
    VALUE_QUANT,
    FinancialSnapshot,
    _equity,
    _roe,
    _roe_stability_3y,
)
from app.utils.duckdb_write_lock import duckdb_write_lock


def _coverage(rows, as_of: date, year: int, quarter: int) -> dict:
    """Count complete annual pairs. Input contains one latest row per statement key."""
    month = quarter * 3
    periods = {y: date(y, month, monthrange(y, month)[1]) for y in range(year - 2, year + 1)}
    pairs = defaultdict(dict)
    counts = Counter()
    for symbol, fiscal_year, end, kind, disclosed, currency, source, metrics in rows:
        key = symbol, fiscal_year
        if (
            end != periods[fiscal_year]
            or disclosed is None
            or not end < disclosed < as_of
            or currency != "CNY"
            or source != "hithink_finance"
        ):
            counts["invalid_or_invisible_rows"] += 1
            continue
        if kind in pairs[key]:
            raise ValueError(f"ambiguous {kind} for {key}")
        pairs[key][kind] = disclosed, json.loads(metrics, parse_float=Decimal)

    by_symbol = defaultdict(dict)
    split = set()
    for (symbol, y), pair in pairs.items():
        if len(pair) != 2:
            continue
        income_date, income = pair["income"]
        balance_date, balance = pair["balance"]
        snapshot = FinancialSnapshot(
            symbol,
            max(income_date, balance_date),
            periods[y],
            y,
            f"Q{quarter}",
            {"income": income, "balance": balance},
        )
        equity = _equity(snapshot)
        roe = _roe(snapshot)
        if (
            not equity
            or not equity.is_finite()
            or equity <= 0
            or roe is None
            or not roe.is_finite()
        ):
            counts["unusable_pairs"] += 1
            continue
        by_symbol[symbol][y] = snapshot
        counts[f"paired_{y}"] += 1
        if income_date != balance_date:
            split.add(symbol)

    digest = sha256()
    complete = 0
    for symbol, history in sorted(by_symbol.items()):
        if history.keys() != periods.keys():
            continue
        current = history[year]
        if any(s.report_date > current.report_date for s in history.values()):
            counts["later_disclosure"] += 1
            continue
        value = _roe_stability_3y(current, list(history.values()))
        if value is None:
            raise ValueError("unexpected incomplete three-year window")
        if complete:
            digest.update(b"\n")
        digest.update(f"{symbol}|{value.quantize(VALUE_QUANT)}".encode())
        complete += 1
        counts["with_split_disclosures"] += int(symbol in split)
    return {**counts, "complete": complete, "diagnostic_sha256": digest.hexdigest()}


def audit(con, *, as_of: date, year: int, quarter: int) -> dict:
    if quarter not in (1, 2, 3, 4) or year < 3:
        raise ValueError("expected a valid quarter and three fiscal years")
    if as_of <= date(year, quarter * 3, monthrange(year, quarter * 3)[1]):
        raise ValueError("expected a completed fiscal period")
    universe = """
        SELECT DISTINCT symbol FROM ctrl.market.daily_bar
        WHERE trade_date=? AND adjust_type='none' AND security_type='stock'
          AND quality_status='trusted' AND NOT coalesce(is_suspect,false)
    """
    size, existing = con.execute(
        f"""
        WITH stocks AS ({universe})
        SELECT (SELECT count(*) FROM stocks), count(DISTINCT symbol)
        FROM ctrl.factor.factor_value JOIN stocks USING(symbol)
        WHERE trade_date=? AND factor_name='roe_stability_3y' AND factor_version='v1'
    """,
        [as_of, as_of],
    ).fetchone()
    if not size:
        raise ValueError("no trusted control stocks on target day")
    result = {
        "research_only": True,
        "pit_verified": False,
        "as_of": as_of.isoformat(),
        "period": f"{year}Q{quarter}",
        "stocks": size,
        "existing_v1": existing,
    }
    for label, prefix in (("control", "ctrl."), ("combined", "")):
        rows = con.execute(
            f"""
            SELECT symbol, fiscal_year, period_end, statement_type, report_date, currency,
                   source_name, metrics
            FROM {prefix}fundamental.financial_statement JOIN ({universe}) USING(symbol)
            WHERE fiscal_year BETWEEN ? AND ? AND fiscal_period=? AND period='quarterly'
              AND statement_type IN ('income','balance')
        """,
            [as_of, year - 2, year, f"Q{quarter}"],
        ).fetchall()
        result[label] = _coverage(rows, as_of, year, quarter)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--quarter", type=int, choices=(1, 2, 3, 4), required=True)
    args = parser.parse_args()
    with duckdb_write_lock(), WarmLayerStore().connect(read_only=True) as con:
        print(json.dumps(audit(con, **vars(args)), sort_keys=True))
