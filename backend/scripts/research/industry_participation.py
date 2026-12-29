"""Single-close participation and return salience of twelve fixed Shanghai ETF proxies.

The population is the reviewed fund basket. No market-wide inference, constituent
reconstruction, trading signals, forecast or original-model replication is implied.
"""

from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from itertools import accumulate, pairwise
from operator import mul

from scripts.ingest import industry_etf_contract as contract, industry_etf_market as market
from scripts.research import industry_etf_signals as etf, industry_rotation as rotation

VERSION = "industry_etf_participation_v1"
SHORT, LONG = 20, 60
DELTA, OFFSET = Fraction(7, 10), Fraction(1, 10)
WINDOWS = {
    SHORT: ("above_mean_20",),
    SHORT + 1: ("above_previous_high_20", "salience_20"),
    LONG: ("above_mean_60",),
}


def _display(value: Fraction) -> str:
    with localcontext(Context(prec=36, rounding=ROUND_HALF_UP)):
        return str(Decimal(value.numerator) / Decimal(value.denominator))


def _summary(as_of: date) -> dict:
    return dict(
        rotation._scope(as_of, version=VERSION, closes=LONG, module="industry_participation"),
        universe="fixed_shanghai_industry_etf_proxies", denominator=len(contract.SYMBOLS),
        diagnostic_only=True, execution_eligible=False, windows={},
        basis="total_return_chain", proportion_unit="fraction", means_include_current=True,
        previous_high_includes_current=False,
        salience_definition=dict(
            return_basis="daily_simple_total_return", observations=SHORT,
            benchmark="daily_arithmetic_mean_of_12_simple_returns",
            sigma="abs(r-benchmark)/(abs(r)+abs(benchmark)+offset)",
            offset=_display(OFFSET), delta=_display(DELTA),
            rank_axis="descending_within_each_etf_over_time", ties="average_occupied_weights",
            weight_sum=SHORT, covariance_ddof=0,
        ),
        above_mean_20=None, above_mean_60=None, above_previous_high_20=None, salience_20=None,
    )


def _window(m, days, count):
    days = days[-count:]
    info = rotation._coverage(m, days, closes=count)
    info.update(required_closes=count, measures=list(WINDOWS[count]))
    if info["shortfall"]:
        reason = "interrupted_basket" if info["gaps"] else "insufficient_history"
        return dict(info, status="blocked", reason=reason), None
    gross = {
        s: tuple(
            etf._daily(m.bars[s, day], m.bars[s, prev], m.events.get((s, day)))
            for prev, day in pairwise(days)
        )
        for s in contract.SYMBOLS
    }
    # Hash the exact dated factors independently from the whole pinned archive.
    digest = contract.digest([
        info["calendar_sha256"], {s: list(map(str, series)) for s, series in gross.items()},
    ])
    return dict(info, status="ok", reason=None, gross_sha256=digest), gross


def _participation(gross, *, previous_high=False):
    members, ties = [], []
    for symbol, factors in gross.items():
        levels = list(accumulate(factors, mul, initial=Fraction(1)))
        reference = max(levels[:-1]) if previous_high else sum(levels) / len(levels)
        if levels[-1] == reference:
            ties.append(symbol)
        elif levels[-1] > reference:
            members.append(symbol)
    size = len(contract.SYMBOLS)
    return dict(
        members=members, count=len(members), ties=ties, tie_count=len(ties),
        denominator=size, proportion=_display(Fraction(len(members), size)),
    )


def _weights(scores: tuple[Fraction, ...]) -> tuple[Fraction, ...]:
    """Share each tied group's full geometric rank mass without breaking ties by date."""
    if len(scores) != SHORT:
        raise ValueError("expected twenty observations per ETF")
    counts = Counter(scores)
    mass = [DELTA**rank for rank in range(1, SHORT + 1)]
    scale = SHORT / sum(mass)
    by_score = {}
    first = 0
    for score in sorted(counts, reverse=True):
        stop = first + counts[score]
        by_score[score] = scale * sum(mass[first:stop]) / counts[score]
        first = stop
    return tuple(by_score[score] for score in scores)


def _salience(gross):
    returns = {s: tuple(x - 1 for x in series) for s, series in gross.items()}
    benchmark = [sum(day) / len(contract.SYMBOLS) for day in zip(*returns.values(), strict=True)]
    members = []
    for symbol, series in returns.items():
        scores = tuple(
            abs(r - b) / (abs(r) + abs(b) + OFFSET)
            for r, b in zip(series, benchmark, strict=True)
        )
        weights = _weights(scores)
        mean = sum(series) / SHORT
        weighted = sum(r * w for r, w in zip(series, weights, strict=True)) / SHORT
        # The mean weight is exactly one, so this difference is population covariance.
        members.append(dict(
            symbol=symbol, industry_proxy=etf.INDUSTRIES[symbol],
            mean_return=_display(mean), weighted_mean_return=_display(weighted),
            population_covariance=_display(weighted - mean), distinct_saliences=len(set(scores)),
            weights_sha256=contract.digest(list(map(str, weights))),
        ))
    return dict(members=members, benchmark_sha256=contract.digest(list(map(str, benchmark))))


def snapshot(m: market.Market, as_of: date) -> dict:
    report, days = rotation._prepare(m, as_of, _summary)
    if contract.SYMBOLS != etf.SYMBOLS or len(contract.SYMBOLS) != 12:
        raise ValueError("unexpected fixed ETF basket")
    report["sources"] = sorted({r.source for r in m.receipts})
    if not days:
        return report
    ready = 0
    for count in WINDOWS:
        info, gross = _window(m, days, count)
        report["windows"][str(count)] = info
        if gross is None:
            continue
        ready += 1
        if count == SHORT + 1:
            report["above_previous_high_20"] = _participation(gross, previous_high=True)
            report["salience_20"] = _salience(gross)
        else:
            report[f"above_mean_{count}"] = _participation(gross)
    metrics = {name: report[name] for measures in WINDOWS.values() for name in measures}
    return dict(
        report, status="ok" if ready == len(WINDOWS) else "partial" if ready else "blocked",
        reason=None if ready == len(WINDOWS) else "incomplete_windows",
        diagnostics_sha256=contract.digest([
            VERSION, str(as_of), report["symbols"], report["salience_definition"],
            report["windows"], metrics,
        ]),
    )


def main(argv=None) -> int:
    return rotation._cli(argv, description=__doc__, summary=_summary, reader=snapshot)


if __name__ == "__main__":
    raise SystemExit(main())
