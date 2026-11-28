"""Compare timestamp evidence at the evening review and before the next opening."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta

import duckdb

from app.config.settings import settings
from scripts.research.freeze_stock_condition_candidates import SHANGHAI, freeze

_COVERAGE_SQL = """
WITH exchange_sessions AS (
    SELECT exchange, trade_date,
           row_number() OVER (PARTITION BY exchange ORDER BY trade_date) AS session,
           lead(trade_date) OVER (PARTITION BY exchange ORDER BY trade_date) AS next_open
    FROM market.trading_calendar
    WHERE exchange IN ('SH', 'SZ') AND is_open
), market_rows AS (
    SELECT m.symbol, m.trade_date, e.session, e.next_open, m.adjust_type,
           m.open, m.high, m.low, m.close, m.amount, m.volume,
           m.special_treatment_status, m.limit_up, m.limit_down,
           CASE WHEN m.created_at IS NOT NULL AND m.updated_at IS NOT NULL THEN
               greatest(timezone('Asia/Shanghai', m.created_at),
                        timezone('Asia/Shanghai', m.updated_at))
           END AS market_ready
    FROM market.daily_bar m JOIN exchange_sessions e
       ON e.exchange = split_part(m.symbol, '.', 2) AND e.trade_date = m.trade_date
    WHERE m.trade_date BETWEEN $lookback_start AND $end_date
      AND m.security_type = 'stock' AND m.adjust_type = 'none'
      AND m.quality_status = 'trusted' AND NOT m.is_suspect
      AND m.close > 0 AND m.amount IS NOT NULL AND m.volume IS NOT NULL
      AND (regexp_matches(m.symbol, '^(600|601|603|605)[0-9]{3}[.]SH$')
           OR regexp_matches(m.symbol, '^(000|001|002|003)[0-9]{3}[.]SZ$'))
), raw_first AS (
    SELECT m.symbol, m.trade_date, min(timezone('Asia/Shanghai', r.imported_at)) AS raw_ready,
           min(timezone('Asia/Shanghai', r.imported_at)) FILTER (
               WHERE r.special_treatment_status = m.special_treatment_status
                 AND r.limit_up = m.limit_up AND r.limit_down = m.limit_down
           ) AS raw_state_and_band_ready
    FROM market_rows m JOIN raw.daily_bar r
       ON r.symbol = m.symbol AND r.trade_date = m.trade_date AND r.adjust_type = m.adjust_type
      AND r.open = m.open AND r.high = m.high AND r.low = m.low AND r.close = m.close
      AND r.amount = m.amount AND r.volume = m.volume
    WHERE r.trade_date BETWEEN $lookback_start AND $end_date
      AND timezone('Asia/Shanghai', r.imported_at) >= m.trade_date::timestamp + interval 15 hours
    GROUP BY m.symbol, m.trade_date
), windows AS (
    SELECT m.*, r.raw_ready, r.raw_state_and_band_ready, count(*) OVER last_21 AS bars,
           count(m.market_ready) OVER last_21 AS market_timestamps,
           count(r.raw_ready) OVER last_21 AS raw_timestamps,
           max(m.market_ready) OVER last_21 AS market_window_ready,
           max(r.raw_ready) OVER last_21 AS raw_window_ready,
           m.trade_date::timestamp + interval 20 hours AS evening,
           m.next_open::timestamp + interval 9 hours + interval 15 minutes AS preopen,
           m.special_treatment_status = 'normal' AND m.limit_up > m.limit_down
               AND m.limit_down > 0 AS status_and_band
    FROM market_rows m LEFT JOIN raw_first r USING (symbol, trade_date)
    WINDOW last_21 AS (PARTITION BY m.symbol ORDER BY m.session
                      RANGE BETWEEN 20 PRECEDING AND CURRENT ROW)
), evidence AS (
    SELECT w.*,
           bars = 21 AND market_timestamps = 21 AND raw_timestamps = 21
               AND market_window_ready < evening AND raw_window_ready < evening AS ready_evening,
           bars = 21 AND market_timestamps = 21 AND raw_timestamps = 21
               AND market_window_ready < preopen AND raw_window_ready < preopen AS ready_preopen
    FROM windows w WHERE w.trade_date BETWEEN $start_date AND $end_date
)
SELECT e.trade_date, min(e.next_open) AS earliest_next_open, count(*) AS trusted_main_board_rows,
       count(*) FILTER (WHERE e.raw_ready < e.preopen) AS exact_raw_match_before_next_open,
       count(*) FILTER (WHERE e.market_ready < e.preopen AND e.raw_ready < e.preopen)
            AS close_provenance_preopen,
       count(*) FILTER (WHERE e.ready_evening) AS lookback_ready_evening,
       count(*) FILTER (WHERE e.ready_preopen) AS lookback_ready_preopen,
       count(*) FILTER (WHERE e.ready_preopen AND e.status_and_band)
            AS also_has_stored_state_and_price_band,
       count(*) FILTER (
            WHERE e.ready_preopen AND e.status_and_band AND e.raw_state_and_band_ready < e.preopen
       )
            AS also_has_matching_raw_state_and_price_band,
       count(*) FILTER (WHERE e.ready_preopen AND e.status_and_band AND EXISTS (
            SELECT 1 FROM market.valuation_snapshot v
            WHERE v.symbol = e.symbol AND v.trade_date BETWEEN e.trade_date - 7 AND e.trade_date
              AND v.close > 0 AND v.pe_ttm > 0 AND v.pb > 0
              AND timezone('Asia/Shanghai', v.created_at) < e.preopen
              AND timezone('Asia/Shanghai', v.updated_at) < e.preopen
       )) AS also_has_recent_valuation_snapshot
FROM evidence e GROUP BY e.trade_date ORDER BY e.trade_date
"""


def audit(connection: duckdb.DuckDBPyConnection, start_date: date, end_date: date) -> list[dict]:
    if not 0 <= (end_date - start_date).days <= 365:
        raise ValueError("use a nonempty audit window of at most one year")
    result = connection.execute(_COVERAGE_SQL, {
        "lookback_start": start_date - timedelta(days=65),
        "start_date": start_date,
        "end_date": end_date,
    })
    fields = [column[0] for column in result.description]
    return [dict(zip(fields, row, strict=True)) for row in result.fetchall()]


def reconstruct_candidates(
    connection: duckdb.DuckDBPyConnection, coverage: list[dict], *, observed_at: datetime,
) -> list[dict]:
    """Apply historical input cutoffs to the current store, without asserting historical rank."""
    if observed_at.utcoffset() is None:
        raise ValueError("an aware observation timestamp is required")
    reconstructed = []
    for row in coverage:
        if not row["lookback_ready_preopen"]:
            continue
        review, execution = row["trade_date"], row["earliest_next_open"]
        auction = datetime.combine(execution, time(9, 15), SHANGHAI)
        cutoff = min(auction - timedelta(microseconds=1), observed_at)
        if cutoff <= datetime.combine(review, time(15, 30), SHANGHAI):
            continue
        result = freeze(connection, execution, cutoff)
        chronological = result["complete_with_chronological_selected_raw"]
        reconstructed.append({
            "signal_date": review, "execution_date": execution, "input_cutoff": cutoff,
            "exact_price_match_windows_preopen": row["lookback_ready_preopen"],
            "selected_raw_windows": result["complete_price_sources"],
            "selected_raw_chronological_windows": chronological,
            "ranked_stocks": result["ranked_price_candidates"],
            "market_valuation_candidates": sum(
                bool(candidate["valuation_inputs"]) for candidate in result["candidates"]
            ),
            "candidates": result["candidates"],
        })
    return reconstructed


def _markdown(coverage: list[dict], reconstructed: list[dict], *, observed_at: datetime) -> str:
    lines = [
        "| 区间 | 读取时间（北京时间） | 有可信日线的信号日 |"
        " 信号日原始状态及价带匹配为正的天数 | 产出 |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    if coverage:
        raw_days = sum(bool(row["also_has_matching_raw_state_and_price_band"]) for row in coverage)
        observed = observed_at.astimezone(SHANGHAI).isoformat(sep=" ")
        lines.append(
            f"| {coverage[0]['trade_date']} 至 {coverage[-1]['trade_date']} | {observed} |"
            f" {len(coverage)} | {raw_days} | 当前库按时点重建候选，未生成成交 |"
        )
    lines.extend([
        "",
        "| 信号日 | 重建截止（北京时间） | 次开前任意同价 raw 窗口 | 选定 raw 窗口 |"
        " 其中血缘顺序成立 | 入选池股数 | 前四证券与技术限价（元） | 其中有匹配估值 |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | ---: |",
    ])
    for row in reconstructed:
        names = "、".join(
            f"{c['symbol']} {c['technical_limit']:.2f}" for c in row["candidates"]
        ) or "—"
        cutoff = row["input_cutoff"].astimezone(SHANGHAI).isoformat(sep=" ")
        lines.append(
            f"| {row['signal_date']} | {cutoff} | {row['exact_price_match_windows_preopen']} |"
            f" {row['selected_raw_windows']} | {row['selected_raw_chronological_windows']} |"
            f" {row['ranked_stocks']} | {names} | {row['market_valuation_candidates']} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--reconstruct-candidates", action="store_true",
                        help="以 Markdown 表输出有价量窗口的信号日和候选重建结果")
    args = parser.parse_args(argv)
    with duckdb.connect(settings.metadata_db_path, read_only=True) as connection:
        connection.execute("SET TimeZone='UTC'")
        connection.execute("BEGIN TRANSACTION")
        observed_at = datetime.now(SHANGHAI)
        result = audit(connection, args.start_date, args.end_date)
        if args.reconstruct_candidates:
            reconstructed = reconstruct_candidates(connection, result, observed_at=observed_at)
            print(_markdown(result, reconstructed, observed_at=observed_at))
        else:
            print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    main()
