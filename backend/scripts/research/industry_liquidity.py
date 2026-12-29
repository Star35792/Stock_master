"""One settled volume, turnover and price observation for the fixed Shanghai ETF basket."""

from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from itertools import accumulate
from math import isqrt
from operator import mul

from scripts.ingest import industry_etf_contract as contract, industry_etf_market as market
from scripts.research import industry_etf_signals as etf, industry_rotation as rotation
from scripts.research.industry_participation import _display

VERSION = "industry_liquidity_v1"
SHORT, TERM, LONG = 5, 11, 20


def _summary(as_of: date):
    scope = rotation._scope(
        as_of, version=VERSION, closes=LONG, module="industry_liquidity",
    )
    return dict(
        scope, benchmark=None, diagnostic_only=True, execution_eligible=False,
        universe="fixed_shanghai_industry_etf_proxies", denominator=len(contract.SYMBOLS),
        price_basis="total_return_chain", volume_basis="units_in_final_share_scale",
        amount_basis="nominal_cny", std_ddof=1, windows={},
    )


def _whole(value):
    if (type(value) is not Decimal or not value.is_finite() or value.as_tuple().exponent < -6
            or not 0 < value < 10**16 or value != value.to_integral_value()):
        raise ValueError("invalid ETF volume or turnover")
    return Fraction(value)


def _inputs(m, symbol, days):
    bars = [m.bars[symbol, d] for d in days]
    amounts = [_whole(b.amount) for b in bars]
    volumes = [_whole(b.volume) for b in bars]
    gross = []
    units = Fraction(1)
    for i in range(len(bars)-1, 0, -1):
        event = m.events.get((symbol, days[i]))
        gross.append(etf._daily(bars[i], bars[i-1], event))
        volumes[i] *= units
        if event:
            units *= Fraction(event.split_ratio)
    volumes[0] *= units
    levels = list(accumulate(reversed(gross), mul, initial=Fraction(1)))
    return levels, volumes, amounts


def _root(value):
    """Round a positive rational square root once to 36 significant digits."""
    if not value:
        return Decimal(0)
    n, d = value.numerator, value.denominator
    order = (Decimal(n).adjusted() - Decimal(d).adjusted()) // 2
    shift = 35 - order
    n *= 10**max(0, 2*shift)
    d *= 10**max(0, -2*shift)
    if n < d * 10**70:  # the quotient's leading digit was one place lower
        n *= 100
        shift += 1
    below = isqrt(n // d)
    rounded = below + (4*n >= d*(2*below+1)**2)
    with localcontext(Context(prec=36, rounding=ROUND_HALF_UP)):
        return Decimal(rounded).scaleb(-shift).normalize()


def _std(values):
    mean = sum(values)/len(values)
    return str(_root(sum((v-mean)**2 for v in values)/(len(values)-1)))


def _correlation(levels, volumes):
    n = len(levels)
    lx, vy = sum(levels), sum(volumes)
    xx = n*sum(x*x for x in levels)-lx*lx
    yy = n*sum(y*y for y in volumes)-vy*vy
    flat = [k for k, v in (("total_return_level", xx), ("volume", yy)) if not v]
    if flat:
        return dict(negative_price_volume_correlation=None, constant_fields=flat)
    xy = n * sum(x*y for x, y in zip(levels, volumes, strict=True)) - lx*vy
    magnitude = _root(xy*xy/(xx*yy))
    # The source expression takes the negative of Pearson's r.
    coefficient = magnitude.copy_negate() if xy > 0 else magnitude
    return dict(negative_price_volume_correlation=str(coefficient), constant_fields=[])


def _measure(m, symbol, days):
    levels, volumes, amounts = _inputs(m, symbol, days)
    if len(days) == SHORT:
        return dict(volume_std_units=_std(volumes), amount_std_cny=_std(amounts))
    if len(days) == TERM:
        ten, five = levels[-1]/levels[-11]-1, levels[-1]/levels[-6]-1
        return dict(
            return_10=_display(ten), return_5=_display(five), term_spread=_display(ten-five),
        )
    return _correlation(levels, volumes)


def _window(m, days, count):
    tail = days[-count:]
    info = rotation._coverage(m, tail, closes=count)
    info.update(required_closes=count)
    if info["shortfall"]:
        reason = "interrupted_basket" if info["gaps"] else "insufficient_history"
        return dict(info, status="blocked", reason=reason, results=[])
    values = [
        dict(symbol=s, **_measure(m, s, tail)) for s in contract.SYMBOLS
    ]
    unavailable = sum(bool(row.get("constant_fields")) for row in values)
    state = "blocked" if unavailable == len(values) else "partial" if unavailable else "ok"
    return dict(
        info, status=state, reason="constant_series" if unavailable else None, results=values,
    )


def snapshot(m: market.Market, as_of: date):
    result, days = rotation._prepare(m, as_of, _summary)
    if contract.SYMBOLS != etf.SYMBOLS or len(set(contract.SYMBOLS)) != 12:
        raise ValueError("unexpected fixed ETF basket")
    result["sources"] = sorted({r.source for r in m.receipts})
    if not days:
        return result
    windows = {str(n): _window(m, days, n) for n in (SHORT, TERM, LONG)}
    states = {w["status"] for w in windows.values()}
    state = states.pop() if len(states) == 1 else "partial"
    return dict(
        result, status=state, reason=None if state == "ok" else "see_windows", windows=windows,
        diagnostics_sha256=contract.digest([VERSION, str(as_of), windows]),
    )


def main(argv=None):
    return rotation._cli(argv, description=__doc__, summary=_summary, reader=snapshot)


if __name__ == "__main__":
    raise SystemExit(main())
