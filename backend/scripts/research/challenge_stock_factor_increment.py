"""Compare the frozen technical rank with single-factor controls and the starting pool."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from statistics import mean

import duckdb

from app.config.settings import settings
from scripts.research.freeze_stock_condition_candidates import (
    PICKS,
    SHANGHAI,
    Signals,
    _rank_signals,
    _sessions,
    _signal_pool,
)

# These are the two previously observed windows with chronological selected-raw coverage.
EXECUTION_DAYS = (date(2026, 9, 24), date(2026, 9, 28))
HORIZONS = (1, 5)

_LABEL_ROWS = """
    SELECT m.symbol, m.trade_date, m.open, m.low, m.close, {postclose_verified}
    FROM market.daily_bar m
    {lineage_joins}
    WHERE m.symbol IN (SELECT unnest($symbols)) AND m.trade_date IN (SELECT unnest($days))
      AND m.security_type='stock' AND m.adjust_type='none' AND m.quality_status='trusted'
      AND m.is_suspect IS FALSE AND m.is_suspended IS FALSE
      AND m.volume>0 AND m.open>0 AND m.close>0 AND m.low>0 AND m.low<=least(m.open,m.close)
      AND m.high>=greatest(m.open,m.close)
      AND m.created_at<$observed AND m.updated_at<$observed
"""

_LABEL_LINEAGE_JOINS = """
    LEFT JOIN raw.daily_bar r ON r.id=m.selected_raw_id
    LEFT JOIN raw.import_batch b ON b.id=r.batch_id
"""

_POSTCLOSE_VERIFIED = """
    r.symbol=m.symbol AND r.trade_date=m.trade_date
    AND r.security_type=m.security_type AND r.adjust_type=m.adjust_type
    AND r.source_name=m.source_name AND b.source_name=r.source_name
    AND r.open=m.open AND r.high=m.high AND r.low=m.low AND r.close=m.close
    AND r.volume=m.volume AND r.amount=m.amount
    AND r.imported_at >= timezone('Asia/Shanghai', m.trade_date::TIMESTAMP + interval '15:30')
    AND r.imported_at<=m.updated_at AND m.created_at<=m.updated_at
    AND b.status IN ('success','partial')
    AND b.started_at<=r.imported_at AND r.imported_at<=b.finished_at AND b.finished_at<$observed
"""


def ranked_groups(signals: list[Signals]) -> dict[str, tuple[str, ...]]:
    ordered, momentum, volatility = _rank_signals(signals)
    by_momentum = sorted(signals, key=lambda s: (momentum[s.symbol], s.symbol))
    by_volatility = sorted(signals, key=lambda s: (volatility[s.symbol], s.symbol))
    return {
        "双因子": tuple(s.symbol for s in ordered[:PICKS]),
        "仅动量": tuple(s.symbol for s in by_momentum[:PICKS]),
        "仅低波": tuple(s.symbol for s in by_volatility[:PICKS]),
        "全池等权": tuple(sorted(s.symbol for s in signals)),
    }


def _future_sessions(db: duckdb.DuckDBPyConnection, execution: date) -> tuple[date, ...]:
    rows = db.execute("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH', 'SZ') AND is_open AND trade_date>=?
        QUALIFY row_number() OVER (PARTITION BY exchange ORDER BY trade_date) <= ?
        ORDER BY trade_date
    """, [execution, max(HORIZONS)]).fetchall()
    sh = tuple(day for exchange, day in rows if exchange == "SH")
    sz = tuple(day for exchange, day in rows if exchange == "SZ")
    if sh != sz or len(sh) != max(HORIZONS) or sh[0] != execution:
        raise ValueError("incomplete or inconsistent execution calendar")
    return sh


def _label_inputs(
    db: duckdb.DuckDBPyConnection, symbols: tuple[str, ...], forward: tuple[date, ...],
    observed_at: datetime, *, require_postclose_lineage: bool,
) -> tuple[dict[str, dict[date, tuple]], dict[str, set[date]], dict[str, set[date]]]:
    query = _LABEL_ROWS.format(
        postclose_verified=_POSTCLOSE_VERIFIED if require_postclose_lineage else "TRUE",
        lineage_joins=_LABEL_LINEAGE_JOINS if require_postclose_lineage else "",
    )
    prices = defaultdict(dict)
    unverified = defaultdict(set)
    seen = set()
    rows = db.execute(query, {"symbols": list(symbols), "days": list(forward),
                              "observed": observed_at}).fetchall()
    for symbol, day, open_price, low, close, verified in rows:
        if observed_at <= datetime.combine(day, time(15), SHANGHAI):
            continue
        if (symbol, day) in seen:
            raise ValueError("ambiguous trusted forward price")
        seen.add((symbol, day))
        if verified is True:
            prices[symbol][day] = (open_price, low, close)
        else:
            unverified[symbol].add(day)
    actions = defaultdict(set)
    for symbol, day in db.execute("""
        SELECT symbol, ex_date FROM market.corporate_action
        WHERE symbol IN (SELECT unnest(?)) AND ex_date IN (SELECT unnest(?))
          AND created_at<? AND updated_at<?
    """, [list(symbols), list(forward), observed_at, observed_at]).fetchall():
        actions[symbol].add(day)
    return prices, actions, unverified


def _label_prices(
    db: duckdb.DuckDBPyConnection, symbols: tuple[str, ...], forward: tuple[date, ...],
    observed_at: datetime,
) -> tuple[dict[str, dict[date, tuple]], dict[str, set[date]]]:
    prices, actions, _ = _label_inputs(
        db, symbols, forward, observed_at, require_postclose_lineage=False,
    )
    return prices, actions


def _measure(
    days: tuple[date, ...], prices: dict[date, tuple], actions: set[date], limit: Decimal,
) -> tuple[Decimal, bool] | None:
    if actions.intersection(days) or any(day not in prices for day in days):
        return None
    start_open = prices[days[0]][0]
    last_close = prices[days[-1]][2]
    return last_close / start_open - 1, any(prices[day][1] <= limit for day in days[:3])


def compare_window(
    db: duckdb.DuckDBPyConnection, execution: date, observed_at: datetime,
) -> list[dict]:
    if observed_at.utcoffset() is None:
        raise ValueError("an aware observation timestamp is required")
    cutoff = datetime.combine(execution, time(9, 15), SHANGHAI) - timedelta(microseconds=1)
    if cutoff >= observed_at:
        raise ValueError("historical comparison requires a completed signal cutoff")
    sessions = _sessions(db, execution, cutoff)
    signals, evidence, _, _ = _signal_pool(db, sessions, cutoff)
    eligible = [signal for signal in signals
                if all(row[6] <= row[5] for row in evidence[signal.symbol])]
    if len(eligible) < PICKS:
        raise ValueError("fewer than four ranked stocks with chronological selected-raw evidence")
    groups = ranked_groups(eligible)
    limits = {s.symbol: s.technical_limit for s in eligible}
    # Forward prices and corporate actions only label the already-fixed groups.
    forward = _future_sessions(db, execution)
    prices, actions = _label_prices(db, groups["全池等权"], forward, observed_at)

    report = []
    for horizon in HORIZONS:
        days = forward[:horizon]
        event_affected = {s for s in limits if actions.get(s, set()).intersection(days)}
        labels = {s: _measure(days, prices.get(s, {}), actions.get(s, set()), limits[s])
                  for s in limits}
        touch_days = days[:3]
        touch_labels = labels if touch_days == days else {
            s: _measure(touch_days, prices.get(s, {}), actions.get(s, set()), limits[s])
            for s in limits
        }
        for name, symbols in groups.items():
            values = [labels[s] for s in symbols if labels[s] is not None]
            touches = [touch_labels[s][1] for s in symbols if touch_labels[s] is not None]
            # Keep a short group incomplete rather than replacing missing or suspended names.
            complete = len(values) == len(symbols)
            average = (
                mean(r[0] for r in values) if values and (complete or name == "全池等权") else None
            )
            report.append({
                "signal_day": sessions[-1], "first_day": days[0], "last_day": days[-1],
                "group": name, "selected": len(symbols), "known": len(values),
                "average": average, "touched": sum(touches), "touch_known": len(touches),
                "event_affected": sum(s in event_affected for s in symbols),
                "names": symbols if name != "全池等权" else (),
            })
    return report


def _table(rows: list[dict]) -> str:
    lines = [
        "| 信号日 | 价格参考区间 | 排名方案 | 前四 | 有标签/入池 |"
        " 公司行为缺标签 | 行情缺标签 | 有标签子集的等权开至收变化 |"
        " 最多前三日内触及技术价 |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        average = row["average"]
        value = f"{average:+.2%}" if average is not None else "—"
        names = "、".join(row["names"]) or "全池"
        missing_prices = row["selected"] - row["known"] - row["event_affected"]
        lines.append(
            f"| {row['signal_day']} | {row['first_day']} 至 {row['last_day']} |"
            f" {row['group']} | {names} | {row['known']}/{row['selected']} |"
            f" {row['event_affected']} | {missing_prices} | {value} |"
            f" {row['touched']}/{row['touch_known']} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("BEGIN TRANSACTION")
        as_of = datetime.now(SHANGHAI)
        report = [row for day in EXECUTION_DAYS for row in compare_window(db, day, as_of)]
    print(_table(report))


if __name__ == "__main__":
    main()
