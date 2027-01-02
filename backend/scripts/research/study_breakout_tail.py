"""Same-day right-tail attribution for the frozen mild breakout screen, research only."""

import argparse
import json
import statistics
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

import duckdb

from app.repositories.warm_layer import WarmLayerStore

START = date(2016, 10, 26)
END = date(2026, 12, 30)
SCALE = 100_000_000

_CALENDAR = """
CREATE TEMP TABLE sessions AS
WITH dates AS (
    SELECT trade_date FROM market.trading_calendar
    WHERE exchange IN ('SH', 'SZ') AND is_open AND trade_date BETWEEN ? AND ?
    GROUP BY trade_date HAVING count(DISTINCT exchange) = 2
)
SELECT trade_date, row_number() OVER (ORDER BY trade_date) AS seq FROM dates
"""

_REGIME = """
CREATE TEMP TABLE regime AS
WITH trend AS (
    SELECT seq, sessions.trade_date, close,
           count(close) OVER frame AS observations, sum(close) OVER frame AS total
    FROM sessions LEFT JOIN (
        SELECT trade_date, close FROM market.daily_bar
        WHERE security_type = 'index' AND symbol = '000300.SH' AND adjust_type = 'none'
          AND quality_status = 'trusted' AND NOT coalesce(is_suspect, false) AND close > 0
    ) idx USING (trade_date)
    WINDOW frame AS (ORDER BY seq ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)
)
SELECT seq, trade_date, close * 20 > total AS strong
FROM trend WHERE observations = 20 AND seq > 20 AND seq + 20 <= (SELECT max(seq) FROM sessions)
"""

_BARS = """
CREATE TEMP TABLE bars AS
SELECT symbol, seq, bar.close AS raw_close, bar.amount, bar.volume,
       bar.special_treatment_status AS st,
       bar.open AS raw_open, bar.high = bar.low AS flat,
       bar.limit_up, bar.limit_down, adj.qfq_factor AS factor,
       (adj.open * 100000000000000)::HUGEINT AS opening,
       (adj.close * 100000000000000)::HUGEINT AS closing
FROM market.daily_bar bar JOIN market.prices_qfq adj USING (symbol, trade_date)
JOIN sessions USING (trade_date)
WHERE bar.security_type = 'stock' AND bar.adjust_type = 'none'
  AND bar.quality_status = 'trusted' AND NOT coalesce(bar.is_suspect, false)
  AND bar.is_suspended = false AND bar.volume > 0 AND bar.amount > 0
  AND bar.close > 0 AND bar.open > 0 AND bar.high >= bar.low AND bar.low > 0
  AND adj.security_type = 'stock' AND adj.open > 0 AND adj.close > 0
  AND substr(symbol, 1, 3) IN ('600', '601', '603', '605', '000', '001', '002', '003')
"""

_SCREEN = """
CREATE TEMP TABLE screen AS
WITH history AS (
    SELECT symbol, seq, raw_close, closing, st, volume,
           count(*) OVER prior AS observations, max(closing) OVER prior AS peak,
           min(closing) OVER prior AS trough,
           sum(volume) OVER prior AS total_volume, sum(amount) OVER prior AS turnover
    FROM bars
    WINDOW prior AS (PARTITION BY symbol ORDER BY seq RANGE BETWEEN 20 PRECEDING AND 1 PRECEDING)
), eligible AS (
    SELECT seq, symbol, closing, st, (peak - trough) * 100000000000000 // trough AS width,
           closing > peak AND volume * 20 >= total_volume AND volume * 40 < total_volume * 3
               AS mild,
           (closing - peak) * 100000000000000 // peak AS strength
    FROM history JOIN regime USING (seq)
    WHERE strong AND observations = 20 AND turnover >= 1000000000 AND raw_close >= 3
      AND (st IS NULL OR st = 'normal')
)
SELECT seq, symbol, closing, width, st IS NULL AS unknown_st, mild,
       mild AND row_number() OVER (PARTITION BY seq, mild ORDER BY strength, symbol) <= 5 AS pick
FROM eligible
"""

_PATHS = """
CREATE TEMP TABLE paths AS
SELECT seq, symbol, opening, closing, raw_open, raw_close, flat, limit_up, limit_down,
       lag(closing) OVER (PARTITION BY symbol ORDER BY seq) AS previous,
       count(factor) OVER holding = 21 AND min(factor) OVER holding = max(factor) OVER holding
           AND min(factor) OVER holding > 0 AS continuous
FROM bars
WINDOW holding AS (PARTITION BY symbol ORDER BY seq RANGE BETWEEN CURRENT ROW AND 20 FOLLOWING)
"""

_LABELS = f"""
CREATE TEMP TABLE events AS
WITH matched AS (
    SELECT screen.seq, screen.symbol, pick, mild, width, unknown_st, origin.continuous,
           NOT coalesce(buy.limit_up > 0, false) AS buy_proxy,
           NOT coalesce(sell.limit_down > 0, false) AS sell_proxy,
           CASE
             WHEN buy.opening IS NULL THEN 'missing_open'
             WHEN buy.flat THEN 'flat_entry'
             WHEN CASE WHEN buy.limit_up > 0 THEN buy.raw_open >= buy.limit_up
                       ELSE buy.opening * 1000 >= screen.closing * 1095 END THEN 'up_limit'
             WHEN sell.closing IS NULL THEN 'missing_close'
             WHEN CASE WHEN sell.limit_down > 0 THEN sell.raw_close <= sell.limit_down
                       ELSE sell.closing * 1000 <= sell.previous * 905 END THEN 'down_limit'
             ELSE 'measured'
           END AS outcome,
           buy.opening AS entry_price, fifth.closing AS day5, sell.closing AS day20
    FROM screen JOIN paths origin USING (seq, symbol)
    LEFT JOIN paths buy ON buy.symbol = screen.symbol AND buy.seq = screen.seq + 1
    LEFT JOIN paths fifth ON fifth.symbol = screen.symbol AND fifth.seq = screen.seq + 5
    LEFT JOIN paths sell ON sell.symbol = screen.symbol AND sell.seq = screen.seq + 20
)
SELECT seq, symbol, pick, mild, width, unknown_st, continuous, outcome,
       buy_proxy AND entry_price IS NOT NULL AS entry_proxy,
       sell_proxy AND day20 IS NOT NULL AS exit_proxy,
       CASE WHEN outcome IN ('measured', 'down_limit') THEN
           ((day20 * {SCALE} + entry_price // 2) // entry_price - {SCALE})::BIGINT END AS ret,
       CASE WHEN outcome = 'measured' THEN
           ((day5 * {SCALE} + entry_price // 2) // entry_price - {SCALE})::BIGINT END AS early,
       day20 * 5 >= entry_price * 6 AS big,
       day20 * 5 <= entry_price * 4 AS crash
FROM matched
"""


def _ratio(total: int, count: int) -> Decimal:
    return Decimal(total) / count


def _average(values) -> Decimal:
    samples = list(values)
    return sum(samples, Decimal(0)) / len(samples)


def _audit(connection) -> dict:
    counts = connection.execute("""
        SELECT CASE WHEN pick THEN 'top5' WHEN mild THEN 'other_mild' ELSE 'non_mild' END,
               outcome, count(*), count_if(unknown_st), count_if(entry_proxy),
               count_if(exit_proxy), count_if(continuous)
        FROM events GROUP BY 1, 2 ORDER BY 1, 2
    """).fetchall()
    result = defaultdict(dict)
    for arm, outcome, total, unknown, entry_proxy, exit_proxy, clean in counts:
        result[arm][outcome] = dict(
            events=total, unknown_st=unknown, entry_proxy=entry_proxy,
            exit_proxy=exit_proxy, continuous=clean,
        )
    return dict(result)


def _concentration(rows: list) -> dict:
    if not rows:
        return {"events": 0}
    returns = sorted((row[2] for row in rows), reverse=True)
    tail = [row for row in rows if row[4]]
    rest = [row[2] for row in rows if not row[4]]
    staged = [row for row in tail if row[3] is not None]
    months, symbols = Counter(), Counter()
    for trade_date, symbol, ret, _, _ in tail:
        months[trade_date.strftime("%Y-%m")] += ret
        symbols[symbol] += ret
    size = len(rows)
    extreme = (size + 99) // 100
    gross = sum(returns)
    tail_sum = sum(months.values())
    return {
        "events": size, "tail_events": len(tail), "tail_rate": _ratio(len(tail), size),
        "mean": _ratio(gross, size * SCALE),
        "median": statistics.median(map(Decimal, returns)) / SCALE,
        "tail_contribution": _ratio(tail_sum, size * SCALE),
        "rest_contribution": _ratio(gross - tail_sum, size * SCALE),
        "rest_mean": _ratio(sum(rest), len(rest) * SCALE) if rest else None,
        "top_1pct_count": extreme,
        "top_1pct_contribution": _ratio(sum(returns[:extreme]), size * SCALE),
        "mean_without_top_1pct": _ratio(sum(returns[extreme:]), (size - extreme) * SCALE)
        if size > extreme else None,
        "tail_symbols": len(symbols), "tail_months": len(months),
        "top_5_months": {
            key: _ratio(value, tail_sum) for key, value in months.most_common(5)
        },
        "top_5_symbol_share": _ratio(sum(value for _, value in symbols.most_common(5)), tail_sum)
        if tail else None,
        "tail_with_day5": len(staged),
        "tail_mean_first_5": _ratio(sum(row[3] for row in staged), len(staged) * SCALE)
        if staged else None,
        "tail_mean_last_15": _ratio(sum(row[2] - row[3] for row in staged), len(staged) * SCALE)
        if staged else None,
    }


def _daily(connection, *, continuous: bool = False, mark_blocked: bool = False) -> dict:
    grouped = connection.execute("""
        SELECT seq, pick, mild, count(*), sum(ret), count_if(big), sum(if(big, ret, 0))
        FROM events
        WHERE (outcome = 'measured' OR (? AND outcome = 'down_limit')) AND (NOT ? OR continuous)
        GROUP BY seq, pick, mild ORDER BY seq, pick, mild
    """, [mark_blocked, continuous]).fetchall()
    days = defaultdict(dict)
    for seq, pick, mild, *metrics in grouped:
        arm = "top5" if pick else "other_mild" if mild else "non_mild"
        days[seq][arm] = metrics
    for groups in days.values():
        groups["pool"] = [sum(column) for column in zip(*groups.values(), strict=True)]
    return days


def _paired(days: dict, dates: list[int]) -> dict:
    pairs = [days[seq] for seq in dates if seq in days and "top5" in days[seq]
             and "other_mild" in days[seq]]
    result = {
        "regime_days": len(dates),
        "days_with_top5": sum("top5" in days.get(seq, {}) for seq in dates),
        "paired_days": len(pairs),
    }
    if not pairs:
        return result
    for arm in ("top5", "other_mild", "pool"):
        sample = [pair[arm] for pair in pairs]
        result[arm] = {
            "events": sum(row[0] for row in sample),
            "mean": _average(_ratio(row[1], row[0] * SCALE) for row in sample),
            "tail_rate": _average(_ratio(row[2], row[0]) for row in sample),
            "tail_contribution": _average(_ratio(row[3], row[0] * SCALE) for row in sample),
            "rest_contribution": _average(
                _ratio(row[1] - row[3], row[0] * SCALE) for row in sample
            ),
        }
    for benchmark in ("other_mild", "pool"):
        result[f"vs_{benchmark}"] = {
            key: result["top5"][key] - result[benchmark][key]
            for key in ("mean", "tail_rate", "tail_contribution", "rest_contribution")
        }
    for cost in (25, 50):
        result[f"top5_after_{cost}bp"] = result["top5"]["mean"] - _ratio(cost, 10000)
    result["joint_positive"] = (
        all(result["vs_other_mild"][key] > 0 for key in ("mean", "tail_rate", "tail_contribution"))
        and result["top5_after_25bp"] > 0 and result["top5_after_50bp"] > 0
    )
    return result


class _Candidate(NamedTuple):
    symbol: str
    width: int
    pick: bool
    measured: bool
    ret: int | None
    big: bool | None
    crash: bool | None


def _match(candidates: list[_Candidate]) -> tuple[int, dict]:
    picks = [row for row in candidates if row.pick]
    others = [row for row in candidates if not row.pick]
    groups = {"top5": [], "matched": [], "other_mild": [row for row in others if row.measured]}
    if others:
        for pick in picks:
            twin = min(others, key=lambda row: (abs(pick.width - row.width), row.symbol))
            if pick.measured and twin.measured:
                groups["top5"].append(pick)
                groups["matched"].append(twin)
    return len(picks), groups


def _range_attribution(matched: dict, dates: list[int]) -> dict:
    samples = [matched[seq] for seq in dates if seq in matched]
    days = [groups for _, groups in samples if groups["top5"]]
    result = {
        "planned": sum(count for count, _ in samples),
        "pairs": sum(len(day["top5"]) for day in days),
        "days": len(days),
        "distinct_matches_by_date": sum(
            len({row.symbol for row in day["matched"]}) for day in days
        ),
    }
    if not days:
        return result
    for arm in ("top5", "matched", "other_mild"):
        daily = []
        for groups in days:
            rows = groups[arm]
            size = len(rows)
            daily.append({
                "width": _ratio(sum(row.width for row in rows), size * 10**14),
                "mean": _ratio(sum(row.ret for row in rows), size * SCALE),
                "tail_rate": _ratio(sum(row.big for row in rows), size),
                "crash_rate": _ratio(sum(row.crash for row in rows), size),
                "tail_contribution": _ratio(sum(row.ret for row in rows if row.big), size * SCALE),
                "crash_contribution": _ratio(
                    sum(row.ret for row in rows if row.crash), size * SCALE
                ),
                "middle_contribution": _ratio(
                    sum(row.ret for row in rows if not row.big and not row.crash), size * SCALE
                ),
            })
        result[arm] = {key: _average(day[key] for day in daily) for key in daily[0]}
    for benchmark in ("other_mild", "matched"):
        result[f"vs_{benchmark}"] = {
            key: value - result[benchmark][key] for key, value in result["top5"].items()
        }
    before, after = result["vs_other_mild"], result["vs_matched"]
    result["narrowing"] = (
        all(before[key] < 0 for key in ("width", "tail_rate", "crash_rate"))
        and all(abs(after[key]) < abs(before[key])
                for key in ("width", "tail_rate", "crash_rate", "mean"))
    )
    return result


def _tail_context(connection, daily: dict) -> dict:
    winners = connection.execute(
        "SELECT seq, ret FROM events "
        "WHERE pick AND outcome = 'measured' AND big ORDER BY seq, symbol"
    ).fetchall()
    if not winners:
        return {"events": 0}
    market = [daily[seq]["pool"] for seq, _ in winners]
    beats = sum(
        (ret - SCALE // 5) * pool[0] >= pool[1]
        for (_, ret), pool in zip(winners, market, strict=True)
    )
    return {
        "events": len(winners),
        "mean": _average(_ratio(ret, SCALE) for _, ret in winners),
        "same_day_pool_mean": _average(_ratio(pool[1], pool[0] * SCALE) for pool in market),
        "pool_positive": sum(pool[1] > 0 for pool in market),
        "beat_pool_by_20pp": beats,
        "beat_pool_by_20pp_share": _ratio(beats, len(market)),
    }


def _summarize(connection, calendar: list) -> dict:
    split_seq, split_date, _ = calendar[len(calendar) * 7 // 10]
    strong = {seq: day for seq, day, above in calendar if above}
    samples = {
        "early": [seq for seq in strong if seq + 20 < split_seq],
        "late": [seq for seq in strong if seq >= split_seq],
        "full": list(strong),
    }
    picks = connection.execute("""
        SELECT trade_date, symbol, ret, early, big FROM events JOIN sessions USING (seq)
        WHERE pick AND outcome = 'measured' ORDER BY seq, symbol
    """).fetchall()
    daily = _daily(connection)
    clean = _daily(connection, continuous=True)
    marked = _daily(connection, mark_blocked=True)
    candidates = defaultdict(list)
    for seq, *fields in connection.execute("""
        SELECT seq, symbol, width, pick, outcome = 'measured', ret, big, crash
        FROM events WHERE mild ORDER BY seq, symbol
    """).fetchall():
        candidates[seq].append(_Candidate(*fields))
    matched = {seq: _match(rows) for seq, rows in candidates.items()}
    ranges = {key: _range_attribution(matched, dates) for key, dates in samples.items()}
    paired = {key: _paired(daily, dates) for key, dates in samples.items()}
    by_year = defaultdict(list)
    for seq, day in strong.items():
        by_year[day.year].append(seq)
    return {
        "eligible_signal_dates": len(calendar), "first_signal_date": calendar[0][1],
        "last_signal_date": calendar[-1][1], "late_start": split_date,
        "purged_early_regime_days": sum(split_seq - 20 <= seq < split_seq for seq in strong),
        "audit": _audit(connection), "top5_per_event": _concentration(picks),
        "paired": paired,
        "continuous": {key: _paired(clean, dates) for key, dates in samples.items()},
        "mark_blocked": {key: _paired(marked, dates) for key, dates in samples.items()},
        "tail_context": _tail_context(connection, daily),
        "prior_range": ranges,
        "range_supported": all(ranges[key].get("narrowing", False) for key in ("early", "late")),
        "year": {year: _paired(daily, dates) for year, dates in by_year.items()},
        "phase": {
            offset: _paired(daily, [seq for seq in strong if seq % 20 == offset])
            for offset in range(20)
        },
        "screen_pass": all(paired[key].get("joint_positive", False) for key in ("early", "late")),
    }


def study(connection) -> dict:
    connection.execute(_CALENDAR, [START, END])
    connection.execute(_REGIME)
    calendar = connection.execute("SELECT * FROM regime ORDER BY seq").fetchall()
    if not calendar or len({row[0] for row in calendar}) != len(calendar):
        raise ValueError("Missing or duplicate regime dates")
    connection.execute(_BARS)
    duplicate = connection.execute(
        "SELECT symbol, seq FROM bars GROUP BY symbol, seq HAVING count(*) > 1 LIMIT 1"
    ).fetchone()
    if duplicate:
        raise ValueError(f"Duplicate stock session: {duplicate}")
    row_count, checksum = connection.execute(
        "SELECT count(*), sum(hash(bars)) FROM bars"
    ).fetchone()
    connection.execute(_SCREEN)
    connection.execute(_PATHS)
    connection.execute("DROP TABLE bars")
    connection.execute(_LABELS)
    result = _summarize(connection, calendar)
    result["inputs"] = {
        "duckdb": duckdb.__version__, "stock_rows": row_count, "stock_hash_sum": str(checksum),
        "regime_sha256": sha256(str(calendar).encode()).hexdigest(),
        "calendar_sha256": sha256(str(connection.execute(
            "SELECT * FROM sessions ORDER BY seq"
        ).fetchall()).encode()).hexdigest(),
    }
    return result


def _serialize(value):
    if isinstance(value, Decimal):
        return str(value.quantize(Decimal("0.00000001")))
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(type(value))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-tag")
    args = parser.parse_args()
    store = WarmLayerStore()
    release = args.release_tag or store.latest_release_tag
    if not release:
        raise RuntimeError("No warm release")
    with store.connect(release_tag=release, read_only=True) as connection:
        connection.execute("SET memory_limit = '3GB'")
        connection.execute("SET threads = 2")
        report = study(connection)
    report.update(
        research_only=True, execution_eligible=False, release_tag=release,
        script_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        start=START, end=END, threshold=Decimal("0.20"),
        units="decimal returns, same-date equal weight; fixed round-trip costs only",
        plan="20270101-2108-breakout-tail-plan.md",
        followup="20270101-2117-breakout-range-plan.md",
    )
    print(json.dumps(report, default=_serialize, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
