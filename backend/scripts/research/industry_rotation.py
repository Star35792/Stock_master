"""One close-only RRG observation for the fixed Shanghai industry ETF basket.

Method reference: QuantsPlaybook 3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39,
C-择时类/相对旋转图RRG行业轮动/src/factor_algo.py. The units here are ETFs.
The benchmark is their daily equal-weight growth, with no inferred constituents.
"""

import argparse
import json
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal as D, DecimalException, localcontext
from itertools import pairwise

import duckdb
from sqlalchemy.exc import SQLAlchemyError

from scripts.ingest import industry_etf_contract as contract, industry_etf_market as market
from scripts.research import industry_etf_signals as etf

VERSION = "industry_etf_rotation_v1"
STRENGTH, MOMENTUM, SMOOTH = 220, 60, 20
CLOSES = 1 + STRENGTH + MOMENTUM + 2*(SMOOTH-1)
UNIT = D("1e-10")


def _scope(as_of: date, *, version: str, closes: int, module: str) -> dict:
    return dict(
        version=version, research_only=True, ex_post=True, automatic_promotion=False,
        pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
        as_of=str(as_of), status="blocked",
        benchmark="fixed_etfs_daily_equal_weight_total_return",
        symbols=list(contract.SYMBOLS), required_closes=closes,
        archive=dict(
            version=market.VERSION, start=str(contract.START), end=str(contract.END),
            sessions=contract.SESSIONS, calendar_sha256=contract.CALENDAR,
            source_sha256=contract.SOURCE_HASH, expected_market_sha256=etf.MARKET_SHA256,
        ),
        retry_command=(
            rf".\.venv\Scripts\python.exe -B -m scripts.research.{module} --as-of {as_of}"
        ),
    )


def _summary(as_of: date) -> dict:
    return dict(
        _scope(as_of, version=VERSION, closes=CLOSES, module="industry_rotation"),
        coordinates=[], strength_lag=STRENGTH, momentum_lag=MOMENTUM, smooth=SMOOTH,
    )


def _coverage(m, days, *, closes=CLOSES):
    gaps, consecutive = [], 0
    for day in days:
        missing, suspended = [], []
        for symbol in contract.SYMBOLS:
            key = symbol, day
            if key in m.suspended:
                if key in m.bars or key in m.events:
                    raise ValueError(f"ambiguous ETF suspension {symbol} {day}")
                suspended.append(symbol)
            elif key not in m.bars:
                missing.append(symbol)
            else:
                close = m.bars[key].close
                if not isinstance(close, D) or not close.is_finite() or close <= 0:
                    raise ValueError(f"invalid ETF close {symbol} {day}")
                event = m.events.get(key)
                if event is not None and any(
                    not isinstance(v, D) or not v.is_finite()
                    for v in (event.split_ratio, event.cash_per_share)
                ):
                    raise ValueError(f"invalid ETF action {symbol} {day}")
        if missing or suspended:
            gaps.append(dict(trade_date=str(day), missing=missing, suspended=suspended))
            consecutive = 0
        else:
            consecutive += 1
    return dict(
        start=str(days[0]) if len(days) == closes else None, end=str(days[-1]),
        available_from=str(days[0]), earlier_sessions_required=closes-len(days),
        consecutive_closes=consecutive, shortfall=closes-consecutive, gaps=gaps,
        calendar_sha256=contract.digest(list(map(str, days))),
    )


def _relative_strength(m, days):
    series = {symbol: [D(1)] for symbol in contract.SYMBOLS}
    for previous, day in pairwise(days):
        daily = {
            s: etf._daily(m.bars[s, day], m.bars[s, previous], m.events.get((s, day)))
            for s in series
        }
        # Keep exact fractions within a single day only. Products across hundreds
        # of days use a fixed Decimal context so denominators stay bounded.
        benchmark = sum(daily.values()) / len(series)
        for symbol, gross in daily.items():
            relative = gross / benchmark
            chain = series[symbol]
            chain.append(chain[-1] * D(relative.numerator) / relative.denominator)
    return series


def _axis(series, lag):
    moves = [100 * series[i] / series[i-lag] for i in range(lag, len(series))]
    return [sum(moves[i-SMOOTH:i])/SMOOTH for i in range(SMOOTH, len(moves)+1)]


def _coordinate(symbol, series):
    ratios = _axis(series, STRENGTH)
    momentum, = _axis(ratios, MOMENTUM)
    # Classify on the two displayed decimals. A point on either axis is neutral.
    x, y = ratios[-1].quantize(UNIT), momentum.quantize(UNIT)
    if x <= 0 or y <= 0:
        raise ValueError("ETF rotation outside supported precision")
    if x == 100 or y == 100:
        quadrant = "neutral"
    elif x > 100:
        quadrant = "leading" if y > 100 else "weakening"
    else:
        quadrant = "improving" if y > 100 else "lagging"
    return dict(
        symbol=symbol, industry_proxy=etf.INDUSTRIES[symbol],
        rs_ratio=str(x), rs_momentum=str(y), quadrant=quadrant,
    )


def _prepare(m: market.Market, as_of: date, summary):
    """Verify the frozen market before cutting an inclusive, bounded session window."""
    if type(as_of) is not date:
        raise ValueError("as_of must be a trading date")
    etf._verify(m)
    if m.research_only is not True or m.pit_verified is not False:
        raise ValueError("unexpected ETF research scope")
    result = summary(as_of)
    result.update(market_sha256=m.sha256, evidence_sha256=m.evidence_sha256)
    if not m.days[0] <= as_of <= m.days[-1]:
        return dict(result, reason="outside_frozen_calendar"), ()
    if as_of not in m.days:
        return dict(result, reason="not_a_session"), ()
    end = m.days.index(as_of) + 1
    return result, m.days[max(0, end-result["required_closes"]):end]


def snapshot(m: market.Market, as_of: date) -> dict:
    """Verify the entire frozen input, then compute only the requested close's window."""
    result, days = _prepare(m, as_of, _summary)
    if not days:
        return result
    window = result["window"] = _coverage(m, days)
    if window["gaps"]:
        return dict(result, reason="interrupted_basket")
    if window["shortfall"]:
        return dict(result, reason="insufficient_history")
    with localcontext(Context(prec=64, rounding=ROUND_HALF_UP)):
        values = [
            _coordinate(symbol, series)
            for symbol, series in _relative_strength(m, days).items()
        ]
    return dict(
        result, status="ok", reason=None, coordinates=values,
        coordinates_sha256=contract.digest([VERSION, str(as_of), values]),
    )


def _date(value):
    day = date.fromisoformat(value)
    if str(day) != value:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")
    return day


def _cli(argv, *, description, summary, reader) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--as-of", type=_date, required=True, metavar="YYYY-MM-DD")
    day = parser.parse_args(argv).as_of
    if not contract.START <= day <= contract.END:
        report = dict(summary(day), reason="outside_frozen_calendar")
    else:
        try:
            report = reader(market.load_market(), day)
        except (SQLAlchemyError, duckdb.Error, OSError):
            report = dict(summary(day), reason="archive_read_failed")
        except (ValueError, KeyError, TypeError, DecimalException, OverflowError) as exc:
            # Do not echo connection strings, raw records or traceback text.
            reason = {
                "run in the backend owning the existing main database": "owner_database_required",
                "partial or duplicated industry ETF archive": "archive_incomplete_or_duplicated",
                "incomplete or oversized industry ETF scope": "archive_missing_or_wrong_scope",
                "inconsistent frozen Shanghai calendar": "invalid_calendar",
                "Shanghai and Shenzhen calendars differ": "invalid_calendar",
            }.get(str(exc), "unverified_market_inputs")
            report = dict(summary(day), reason=reason)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in {"ok", "partial"} else 1


def main(argv=None) -> int:
    return _cli(argv, description=__doc__, summary=_summary, reader=snapshot)


if __name__ == "__main__":
    raise SystemExit(main())
