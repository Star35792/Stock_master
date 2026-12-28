"""Close-only research indicators and inferred opening limits for 12 named funds."""

from collections import Counter, deque
from dataclasses import astuple, dataclass
from decimal import ROUND_HALF_UP, Decimal as D, localcontext
from fractions import Fraction
from math import isqrt
from types import MappingProxyType

from scripts.ingest import industry_etf_market as market
from scripts.ingest.industry_etf_contract import (
    SOURCE_HASH,
    SYMBOLS,
    check_days,
    digest,
)

VERSION = "industry_etf_total_return_60_v1"
MARKET_SHA256 = "adbab4c5a3b7718bc7ab529f21e17fc24ca19eef77f41b64b93a241dd6693848"
INDUSTRIES = MappingProxyType({
    "512480.SH": "半导体", "512880.SH": "证券Ⅱ", "512800.SH": "银行Ⅱ",
    "512660.SH": "航天装备Ⅱ", "512170.SH": "医疗服务", "512690.SH": "白酒Ⅱ",
    "515030.SH": "电池", "512980.SH": "传媒", "515880.SH": "通信设备",
    "512400.SH": "有色金属", "515220.SH": "煤炭开采", "512200.SH": "房地产开发",
})
TICK = D("0.001")
LIMIT = D("0.10")
SCALE = 10**10


@dataclass(frozen=True, slots=True)
class Candidate:
    symbol: str
    industry: str
    momentum: D
    volatility: D
    z: D
    max_gain: D


def _verify(m):
    check_days(m.days)
    if (
        not m.research_only or m.pit_verified or m.sha256 != MARKET_SHA256
        or set(m.listings) != set(SYMBOLS) or set(INDUSTRIES) != set(SYMBOLS)
        or digest(market._strings(m.receipts)) != m.evidence_sha256
        or digest(sorted([r.symbol, r.source, r.sha256] for r in m.receipts)) != SOURCE_HASH
    ):
        raise ValueError("unexpected ETF market or receipt version")
    if any(
        key != (bar.symbol, bar.trade_date) for key, bar in m.bars.items()
    ) or any(key != (event.symbol, event.ex_date) for key, event in m.events.items()):
        raise ValueError("ETF key differs from its observation")
    if digest({
        "version": market.VERSION, "days": list(map(str, m.days)),
        "listings": {s: str(d) for s, d in m.listings.items()},
        "bars": market._strings(m.bars.values()), "events": market._strings(m.events.values()),
        "suspended": [[s, str(d)] for s, d in sorted(m.suspended)],
    }) != MARKET_SHA256:
        raise ValueError("changed ETF market inputs")


def _rounded(value: Fraction) -> D:
    """Round a rational directly to the stock panel's ten decimal places."""
    q, r = divmod(abs(value.numerator)*SCALE, value.denominator)
    units = q + (2*r >= value.denominator)
    return D(-units if value < 0 else units).scaleb(-10)


def _volatility(gross):
    # Adding one to all returns leaves their population variance unchanged.
    sample = gross[-19:]
    n = len(sample)
    if n != 19:
        raise ValueError("expected 19 complete one-day returns")
    variance = (sum(x*x for x in sample)*n - sum(sample)**2)/(n*n)
    # Round sqrt(variance) from exact integers, including ties at the last half unit.
    a, b = variance.numerator*SCALE*SCALE, variance.denominator
    below = isqrt(a//b)
    return D(below + (4*a >= b*(2*below+1)**2)).scaleb(-10)


def _candidate(symbol, gross, cumulative):
    if len(gross) != 60:
        raise ValueError("expected sixty consecutive close-to-close returns")
    momentum = _rounded(cumulative-1)
    volatility = _volatility(gross)
    if not volatility:
        return None
    z = (momentum/(volatility*D(60).sqrt())).quantize(D("1e-8"), rounding=ROUND_HALF_UP)
    return Candidate(
        symbol, INDUSTRIES[symbol], momentum, volatility, z, _rounded(max(gross[-20:])-1),
    )


def _daily(bar, previous, event):
    ratio = Fraction(1)
    cash = Fraction()
    if event is not None:
        if (
            event.symbol != bar.symbol or event.ex_date != bar.trade_date
            or not event.announced_date <= event.record_date < bar.trade_date
            or event.record_date != previous.trade_date
            or event.kind not in {"cash_dividend", "split", "merge"}
            or event.split_ratio <= 0 or event.cash_per_share < 0
            or (event.kind == "cash_dividend" and (
                event.split_ratio != 1 or not event.cash_per_share
            ))
            or (event.kind == "split" and (event.split_ratio <= 1 or event.cash_per_share))
            or (event.kind == "merge" and (event.split_ratio >= 1 or event.cash_per_share))
        ):
            raise ValueError("ambiguous ETF event chronology")
        ratio, cash = Fraction(event.split_ratio), Fraction(event.cash_per_share)
    return (Fraction(bar.close)*ratio+cash) / Fraction(previous.close)


def _series(m, symbol, counts):
    gross, cumulative, prior = deque(), Fraction(1), None
    for d in m.days:
        key = symbol, d
        if key in m.suspended:
            if key in m.bars or key in m.events:
                raise ValueError("ambiguous suspended ETF observation")
            gross.clear()
            cumulative, prior = Fraction(1), None
            counts["suspended"] += 1
            continue
        bar = m.bars.get(key)
        if not bar or bar.trade_date != d or bar.symbol != symbol or bar.close <= 0:
            raise ValueError("missing or misaligned ETF session")
        if prior is not None:
            factor = _daily(bar, prior, m.events.get(key))
            gross.append(factor)
            cumulative *= factor
            if len(gross) > 60:
                cumulative /= gross.popleft()
        # The resumed close is a new starting point. There is no cross-gap return.
        prior = bar
        if len(gross) < 60:
            counts["warmup"] += 1
            continue
        candidate = _candidate(symbol, tuple(gross), cumulative)
        if candidate is None:
            counts["zero_volatility"] += 1
            continue
        counts["candidates"] += 1
        yield d, candidate


def _limits(reference):
    """Derived ordinary ETF reference. No official daily band feed is implied."""
    if not reference.is_finite() or reference <= 0 or reference % TICK:
        raise ValueError("invalid fund price reference")
    up = (reference*(1+LIMIT)).quantize(TICK, ROUND_HALF_UP)
    down = (reference*(1-LIMIT)).quantize(TICK, ROUND_HALF_UP)
    return max(up, reference+TICK), max(TICK, min(down, reference-TICK))


def _bands(m, symbols):
    # Only the preceding session's unadjusted close supplies today's executable range.
    result = {}
    for symbol in symbols:
        if symbol not in INDUSTRIES:
            raise ValueError("unknown fund limit regime")
        for previous, d in zip(m.days[:-1], m.days[1:], strict=True):
            key = symbol, d
            prior = symbol, previous
            if key in m.suspended or key in m.events or prior in m.suspended:
                continue
            if prior not in m.bars or key not in m.bars:
                raise ValueError("missing price not explained by a suspension")
            result[key] = _limits(m.bars[prior].close)
    return result


def bands(m):
    """Return (upper, lower) by symbol and date. Missing keys cannot authorize a fill."""
    _verify(m)
    with localcontext() as ctx:
        ctx.prec = 28
        return _bands(m, SYMBOLS)


def _audit(m, limits):
    """Ex-post diagnostics. No high, low or event-day estimate is used to authorize orders."""
    hits = Counter()
    exceptions = []
    for key, (upper, lower) in limits.items():
        bar = m.bars[key]
        if not (
            lower <= bar.low <= min(bar.open, bar.close)
            and max(bar.open, bar.close) <= bar.high <= upper
        ):
            raise ValueError(f"ETF observations contradict inferred ordinary price band {key}")
        hits["up"] += bar.open == upper
        hits["down"] += bar.open == lower
    for (s, d), event in sorted(m.events.items()):
        record, bar = m.bars[s, event.record_date], m.bars[s, d]
        if (s, d) in limits or not event.announced_date <= event.record_date < d:
            raise ValueError("unsafe ETF ex-session")
        ref = ((record.close-event.cash_per_share)/event.split_ratio).quantize(TICK, ROUND_HALF_UP)
        up, down = _limits(ref)
        exceptions.append({
            "symbol": s, "day": str(d), "kind": event.kind,
            "reference": str(ref), "upper": str(up), "lower": str(down),
            "inside": down <= bar.low <= bar.high <= up,
            "resumed": m.days[m.days.index(d)-1] != event.record_date,
        })
    return {
        "source": "inferred_prior_unadjusted_close", "official_daily_bands": False,
        "rate": str(LIMIT), "tick": str(TICK),
        "inferred": len(limits), "open_at_upper": hits["up"], "open_at_lower": hits["down"],
        "first_day": len(m.listings), "suspended": len(m.suspended),
        "events_withheld": exceptions, "events_outside": sum(not e["inside"] for e in exceptions),
        "bands_sha256": digest([
            [s, str(d), str(up), str(down)] for (s, d), (up, down) in sorted(limits.items())
        ]),
    }


def signals(m):
    """Daily eligible candidates and separate research diagnostics, never portfolio weights."""
    _verify(m)
    panel = {day: {} for day in m.days}
    coverage = {}
    with localcontext() as ctx:
        ctx.prec = 28
        for symbol in SYMBOLS:
            counts = Counter()
            for day, candidate in _series(m, symbol, counts):
                panel[day][symbol] = candidate
            if sum(counts.values()) != len(m.days):
                raise ValueError("incomplete ETF signal coverage")
            coverage[symbol] = dict(counts)
        price_limits = _audit(m, _bands(m, SYMBOLS))
    proof = {
        "version": VERSION, "market_sha256": m.sha256, "evidence_sha256": m.evidence_sha256,
        "research_only": True, "pit_verified": False, "survivorship_bias_resolved": False,
        "coverage": coverage, "candidate_days": sum(map(len, panel.values())),
        "first_signal": next((str(day) for day, rows in panel.items() if rows), None),
        "price_limits": price_limits,
        "signals_sha256": digest([
            [str(d), [list(map(str, astuple(c))) for c in rows.values()]]
            for d, rows in panel.items()
        ]),
    }
    return panel, proof
