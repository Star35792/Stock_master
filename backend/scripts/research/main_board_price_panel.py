"""Stream all eligible stock observations, anchored to the first mixed-account tape."""

from collections import Counter
from datetime import date
from decimal import Decimal as D
from fractions import Fraction
from functools import partial
from itertools import groupby
from types import MappingProxyType
from typing import NamedTuple

import duckdb

from scripts.research import (
    dynamic_stock_universe,
    main_board_opportunities as original,
    mixed_account_market as venue,
)

VERSION = "main_board_price_panel_v1"
INPUT_SHA = "910b4a00675da97e21f329a1c08620fa363c4722954ea79d951b94969fd2804a"
REPORTS_SHA = "0e7f53d759749de0cb58b7a22d66e46f36cedcd806427c1067af669a710495c7"
ranks, replay = original.ranks, original.replay
ref, scope = ranks.ref, ranks.scope
digest = replay.digest
_EXISTING = {
    "liquidity_20": 1, "volatility_20": 2, "momentum_60": 3,
    "momentum_20": 8, "volume_stability_20": 10,
}
_ADDITIONAL = tuple(k for k in dynamic_stock_universe.HISTORY if k not in _EXISTING)


class Stock(NamedTuple):
    symbol: str
    industry: str
    old_rank: int
    liquidity_rank: int
    liquid: bool
    liquidity: D
    momentum_20: D | None
    momentum_60: D | None
    lagged_60: D | None
    volatility: D
    max_gain: D | None
    cash_3y: D | None
    yield_score: Fraction | None
    z: D | None


class SelectionInputs(NamedTuple):
    close: D
    annual_cash: tuple[D, D, D] | None
    volume_stability_20: D | None


class HoldingInputs(NamedTuple):
    """Evidence for the prior watch list. No entry qualification or rank is implied."""

    close: D | None
    annual_cash: tuple[D, D, D] | None
    industry: str


def _sections(con, days, *, selection_inputs=False, full_factors=False):
    # Columns through b.close reproduce the archived section hash, including excluded names.
    # panel uses chained ex-date adjustments. Only the yield denominator uses the raw close.
    extra = ",volume_stability_20" if selection_inputs else ""
    if full_factors:
        if not selection_inputs:
            raise ValueError("expanded factor rows require the raw selection fields")
        extra += "," + ",".join(_ADDITIONAL)
    cursor = con.execute(f"""
        WITH status AS (
            SELECT symbol,trade_date,
                bool_and(coalesce(status='normal' AND length(trim(source_name))>0
                                  AND batch_id IS NOT NULL, false)) AS normal
            FROM control.market.security_status_event
            WHERE trade_date BETWEEN ? AND ? GROUP BY symbol,trade_date
        ), observations AS (
            SELECT symbol,trade_date,liquidity_20,volatility_20,momentum_60,
                CASE WHEN count(ret_1d) OVER w20=20 AND min(seq) OVER w20=seq-19
                     THEN max(ret_1d) OVER w20 END AS max_gain,
                momentum_20,
                CASE WHEN lag(seq,80) OVER ordered=seq-80 AND count(ret_1d) OVER w80=80
                     THEN lag(momentum_60,20) OVER ordered END AS lagged_60{extra}
            FROM panel WHERE trade_date<=?
            WINDOW ordered AS (PARTITION BY symbol ORDER BY seq),
                   w20 AS (ordered ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                   w80 AS (ordered ROWS BETWEEN 79 PRECEDING AND CURRENT ROW)
        )
        SELECT p.trade_date,p.symbol,p.liquidity_20,p.volatility_20,p.momentum_60,
               s.normal,b.special_treatment_status,p.max_gain,b.close,p.momentum_20,p.lagged_60
               {extra}
        FROM observations p LEFT JOIN status s USING (symbol,trade_date)
        JOIN market.daily_bar b USING (symbol,trade_date)
        WHERE p.trade_date BETWEEN ? AND ? AND b.adjust_type='none'
        ORDER BY p.trade_date,p.symbol
    """, [days[0], days[-1], days[-1], days[0], days[-1]])
    stream = (row for chunk in iter(lambda: cursor.fetchmany(8192), []) for row in chunk)
    for day, rows in groupby(stream, key=lambda row: row[0]):
        yield day, [row[1:] for row in rows]


def _expand(eligible, risks, extras, labels, dividends):
    high = ranks.old.twice_ranks({s: data[0] for s, data in eligible.items()})
    ordered = sorted(eligible, key=lambda s: (risks[s]-high[s], s))
    volume = sorted(eligible, key=lambda s: (-high[s], s))
    places = {s: i for i, s in enumerate(volume, 1)}
    count = (4*len(eligible)+4)//5
    for i, s in enumerate(ordered, 1):
        liquid, vol, m60 = eligible[s]
        gain, close, m20, prior = extras[s]
        cash = dividends.get(s)
        if (
            not isinstance(close, D) or not close.is_finite() or close <= 0
            or any(v is not None and (not isinstance(v, D) or not v.is_finite())
                   for v in (gain, m20, prior, cash))
            or cash is not None and cash <= 0
            or prior is not None and (m20 is None or m60 is None or gain is None)
        ):
            raise ValueError("missing close or inconsistent trailing stock observations")
        yield Stock(
            s, labels.get(s, original.UNKNOWN), i, places[s], places[s] <= count, liquid,
            m20, m60, prior, vol, gain, cash,
            None if cash is None else Fraction(cash)/(3*Fraction(close)),
            original._score(m60, vol),
        )


def _match(tape, selected, expanded):
    table, arms = tape
    if (
        [v.symbol for v in expanded[:ranks.BAND]] != [s for s, _ in selected]
        or [(table[i][0], table[i][2]) for i in arms["old"]] != selected
    ):
        raise ValueError("original rank band or momentum sign changed")
    present = {v.symbol: v for v in expanded}
    for s, industry, positive, z in table:
        v = present.get(s)
        if (
            v is None or not v.liquid and v.old_rank > ranks.BAND
            or v.industry != industry
            or (None if v.momentum_60 is None else int(v.momentum_60 > 0)) != positive
            or (None if z is None else D(z)) != v.z
        ):
            raise ValueError("original candidate or industry changed")


def _coverage(values):
    return dict(
        eligible=len(values), liquid=sum(v.liquid for v in values),
        momentum_20=sum(v.momentum_20 is not None for v in values),
        momentum_60=sum(v.momentum_60 is not None for v in values),
        lagged_60=sum(v.lagged_60 is not None for v in values),
        max20=sum(v.max_gain is not None for v in values),
        cash_3y=sum(v.cash_3y is not None for v in values),
        unknown_industry=sum(v.industry == original.UNKNOWN for v in values),
        zero_volatility=sum(not v.volatility for v in values),
    )


def _annual_cash(income, symbol):
    if symbol not in income.cash:
        return None
    return tuple(income.annual[y][symbol] for y in range(income.year-3, income.year))


def _supplement(income, rows, eligible):
    """Take a detached snapshot after as_of. Never expose pending or current-year sums."""
    return MappingProxyType({
        s: SelectionInputs(row[7], _annual_cash(income, s), row[10])
        for row in rows if (s := row[0]) in eligible
    })


def _holding_inputs(income, rows, labels, tracked):
    """Use today's raw quote and historical label even after loss of buy eligibility."""
    return MappingProxyType({
        s: HoldingInputs(row[7], _annual_cash(income, s), labels.get(s, original.UNKNOWN))
        for row in rows if (s := row[0]) in tracked
    })


def _factors(rows, eligible):
    """Expose this session's 16 as-of values without joining later returns or the next open."""
    from app.strategies.income_multifactor import MarketFactors

    indices = {**_EXISTING, **{k: i for i, k in enumerate(_ADDITIONAL, 11)}}
    if indices.keys() != set(MarketFactors._fields):
        raise ValueError("different market factor definitions")
    columns = tuple(indices[k] for k in MarketFactors._fields)
    return MappingProxyType({
        row[0]: MarketFactors(*(row[i] for i in columns)) for row in rows if row[0] in eligible
    })


def _panel(
    con, days, universe, tape, first, observe, *,
    selection_inputs=False, tracked=None, full_factors=False,
):
    """Rebuild the entire original segment. Stream only the requested common dates."""
    starts, stops, industries_hash = original._industries(con, days)
    events, actions_hash = original._dividends(con, days, universe)
    income = original._Income(events)
    labels, dropped, coverage = {}, Counter(), Counter()
    evidence, observations, previous, streamed = [], [], [], []
    rated = 0
    sections = _sections(
        con, days, selection_inputs=selection_inputs, full_factors=full_factors,
    )
    for i, (expected, (day, rows)) in enumerate(zip(days, sections, strict=True)):
        if expected != day:
            raise ValueError("panel calendar differs from the frozen segment")
        for symbol in stops[i]:
            labels.pop(symbol)
        for symbol, label in starts[i]:
            if symbol in labels:
                raise ValueError("overlapping industry intervals")
            labels[symbol] = label
        captured = []
        selected, n, exclusions, fingerprint = ranks.rank_day(
            day, universe, (r[:6] for r in rows),
            observe=lambda d, eligible, risks, names, out=captured: out.append((eligible, risks)),
        )
        evidence.append((day, n, fingerprint, exclusions))
        previous.append((day, selected))
        observations.append((day, digest([r[:8] for r in rows])))
        dropped.update(exclusions)
        rated += n
        expanded = tuple(_expand(
            *captured[0], {r[0]: r[6:10] for r in rows}, labels, income.as_of(day),
        ))
        _match(tape[day], selected, expanded)
        if day >= first:
            coverage.update(_coverage(expanded))
            streamed.append((day, digest(expanded)))
            if selection_inputs:
                # Existing positions can lose buy eligibility. Use the full price panel
                # for held-stock observations, without putting them back in the buy pool.
                trends = {r[0]: (r[8], r[3]) for r in rows}
                if len(trends) != len(rows):
                    raise ValueError("duplicate stock trend observation")
                extra = () if tracked is None else (_holding_inputs(income, rows, labels, tracked),)
                if full_factors:
                    extra = (*extra, _factors(rows, captured[0][0]))
                observe(day, expanded, _supplement(income, rows, captured[0][0]),
                        MappingProxyType(trends), *extra)
            else:
                observe(day, expanded)
    sources = dict(
        calendar=digest(days), catalog=universe.sha256, previous=digest(previous),
        actions=actions_hash, industries=industries_hash, sections=digest(observations),
    )
    return dict(
        sessions=len(days), sources=sources, source_sha256=digest(sources),
        eligible_sha256=digest(evidence), rated=rated, removed=dropped,
        emitted=len(streamed), coverage=coverage, panel_sha256=digest(streamed),
    )


def _segment(
    h, label, first, observe, *, selection_inputs=False, tracked=None, full_factors=False,
):
    period = ref.PERIODS[label]
    lo = h.days.index(period.start)
    days = h.days[lo:lo+period.sessions]
    control = h.reference["periods"][label]["control_sha256"]
    expected = h.reports[label]
    with duckdb.connect(config={
        "threads": 2, "memory_limit": "3GB", "max_temp_directory_size": "0B",
    }) as con:
        replay.prepare_market(con, h.store, ref.RELEASE, period.history, period.end)
        universe = scope.catalog(con)
        if (
            universe.sha256 != ranks.CATALOG or days[-1] != period.end or lo < ref.TRAIN
            or ref.period_days(con, period) != h.days[lo-ref.TRAIN:lo]+days
            or control != replay.control_digest(con, period.history, period.end)
        ):
            raise ValueError("changed stock catalog, segment calendar or source")
        scope.verify_days(con, days)
        ref.build_history(con, break_ambiguous_actions=True, ordered_market=full_factors)
        result = _panel(
            con, days, universe, h.tape, first, observe, selection_inputs=selection_inputs,
            tracked=tracked, full_factors=full_factors,
        )
        if (
            expected["factor_version"] != ref.VERSION or expected["version"] != original.VERSION
            or any(result[k] != expected[k] for k in (
                "sessions", "sources", "source_sha256", "eligible_sha256", "rated", "removed",
            ))
            or control != replay.control_digest(con, period.history, period.end)
            or scope.catalog(con).sha256 != universe.sha256
        ):
            raise ValueError("unverified stock source, eligibility or original observations")
    return result


def _check(h):
    if (
        len(h.days) != 2210 or venue.SAMPLE != 1440 or digest(h.proof) != INPUT_SHA
        or digest(h.reports) != REPORTS_SHA or h.proof["archive_sha256"] != venue.SHA256
        or ref.RELEASE != "20261226-1755-delisted-daily-backfill"
        or digest(h.days[-venue.SAMPLE:]) != h.proof["common_calendar"]
        or (h.days[-venue.SAMPLE], h.days[-1]) != (date(2021, 1, 18), date(2026, 12, 25))
    ):
        raise ValueError("expected the original verified mixed-account history")


def stream(
    h, observe, *, progress=None, selection_inputs=False, tracked=None, full_factors=False,
) -> dict:
    """Call observe(day, tuple[Stock,...]) in order. Publish nothing until this returns.

    h is the previously verified mixed_account_market.History. Only a compact shortlist
    should outlive the callback. With selection_inputs=True, a third argument maps
    admitted stocks to today's raw close, three closed years' cash (oldest first)
    and trailing volume stability, if available. A fourth argument gives all observed
    stocks' 20/60-session momentum, including those outside buy eligibility. When the
    caller supplies a tracked set, a fifth argument maps its previously selected names
    with today's quotes to HoldingInputs. Update the set only after observing a close.
    With full_factors the last argument adds all 16 session-local factors.
    The original Stock and source digests are unchanged. No account or file output belongs here.
    """
    _check(h)
    h.verify_derived()
    days = h.days[-venue.SAMPLE:]
    reports, coverage = {}, Counter()
    if full_factors and not selection_inputs:
        raise ValueError("expected current stock inputs for all-factor ranking")
    segment = (partial(_segment, selection_inputs=True, tracked=tracked, full_factors=full_factors)
               if selection_inputs else _segment)
    n = 0
    for label in ranks.study.PERIODS:
        period = ref.PERIODS[label]
        if period.end < days[0]:
            continue

        def emit(day, values, *extra, name=label, last=period.end):
            nonlocal n
            if n == len(days) or days[n] != day:
                raise ValueError("missing or repeated observation day")
            observe(day, values, *extra)
            n += 1
            if progress is not None and (n % 60 == 0 or day == last):
                progress(name, n, day)

        reports[label] = segment(h, label, days[0], emit)
        coverage.update(reports[label]["coverage"])
    if n != len(days):
        raise ValueError("incomplete panel")
    h.verify()
    _check(h)
    return dict(
        version=VERSION, factor_version=ref.VERSION, release=ref.RELEASE,
        research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        inputs_sha256=INPUT_SHA, original_reports_sha256=REPORTS_SHA,
        start=days[0], end=days[-1], sessions=n, calendar_sha256=digest(days),
        coverage=coverage, reports=reports, reports_sha256=digest(reports),
    )
