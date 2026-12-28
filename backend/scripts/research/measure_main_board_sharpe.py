"""Rebuild the matched daily ledgers for an ex-post check of Sharpe measurement."""

import json
from decimal import Decimal as D
from pathlib import Path

from app.backtest.performance import BacktestPerformanceAnalyzer
from scripts.research import (
    attribute_main_board_returns as attribution,
    main_board_income as income,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_main_board_income as fresh,
    replay_main_board_windows as windows,
    replay_small_stock_continuous as carry,
)

VERSION = "main-board-daily-sharpe-v1"
LAG = 20
RATE = D("0.02")
CASH = attribution.small.CASH
YEAR = D(252)


def bartlett(centred, lag):
    """Mean-square zero-padded moving sums give the Bartlett long-run variance in O(n)."""
    n = len(centred)
    if not 0 <= lag < n:
        raise ValueError("lag outside the sample")
    running = squares = D()
    for i in range(n+lag):
        if i < n:
            running += centred[i]
        if i > lag:
            running -= centred[i-lag-1]
        squares += running*running
    return squares / (n*(lag+1))


def ratio(values, scale):
    """Sample standard deviation. Caller removes the first artificial daily zero or stubs."""
    n = len(values)
    if n < 2:
        return None
    average = sum(values, D())/n
    sigma = (sum((v-average)**2 for v in values)/(n-1)).sqrt()
    return average * D(scale).sqrt()/sigma if sigma else None


def metrics(levels, ends):
    if (
        len(levels) <= LAG or levels[0] != CASH or not ends or ends != sorted(set(ends))
        or ends[0] < 0 or ends[-1] != len(levels)-1
        or any(not isinstance(v, D) or not v.is_finite() or v <= 0 for v in levels)
    ):
        raise ValueError("unverified positive equity or calendar")
    result = BacktestPerformanceAnalyzer().analyze_equity(initial_cash=CASH, equities=levels)
    daily = [D(), *(b/a-1 for a, b in zip(levels[:-1], levels[1:], strict=True))]
    n = len(daily)
    mu = sum(daily, D()) / n
    centred = [x-mu for x in daily]
    vol = (bartlett(centred, 0)*YEAR).sqrt()
    lrv = (bartlett(centred, LAG)*YEAR).sqrt()
    check = YEAR*mu/vol if vol else None
    sr = result.sharpe_ratio
    if (
        abs(vol-result.annualized_volatility) > D("1e-13") * max(D(1), vol)
        or (sr is None) != (check is None)
        or (sr is not None and abs(sr-check) > D("1e-13") * max(D(1), abs(check)))
    ):
        raise ValueError("project and independent daily moments disagree")
    # The first and last months in both fixed periods are partial.
    monthly = [levels[b]/levels[a]-1 for a, b in zip(ends[:-2], ends[1:-1], strict=True)]
    return dict(
        total=result.total_return, drawdown=result.maximum_drawdown,
        annual_vol=result.annualized_volatility, sharpe=sr, daily_mean=mu,
        sharpe_2pct=(YEAR*mu-RATE)/vol if vol else None, sample=ratio(daily[1:], 252),
        bartlett=YEAR*mu/lrv if lrv else None, monthly=ratio(monthly, 12),
        full_months=len(monthly), observations=n,
    )


def ledger(points, days, row):
    if ("blocked" in row) == ("total" in row):
        raise ValueError("ambiguous settlement")
    if "blocked" in row:
        return dict(blocked=row["blocked"])
    levels, _ = attribution.levels(points, days)
    ends = carry.month_ends(days)
    if (
        replay.digest(levels) != row["equity_sha256"] or levels[-1] != D(row["final"])
        or [D(v) for v in row["month_ends"]] != [levels[i] for i in ends]
    ):
        raise ValueError("changed daily path or month ends")
    report = metrics(levels, ends)
    if D(row["total"]) != report["total"] or D(row["drawdown"]) != report["drawdown"]:
        raise ValueError("return or maximum drawdown mismatch")
    return dict(**report, equity_sha256=row["equity_sha256"])


def accounts(catalog):
    states = windows.states_for(catalog)
    for mode in attribution.MODES:
        for i in range(60):
            states[60, i, "entry", mode] = paired.Account(mode, catalog)
    return states


class Audit:
    def __init__(self, record):
        self.record = record
        self.history = {}
        self.sources = {
            (r["start"], r["end"]): r for r in record["design"]["sources"]
        }

    def advance(self, con, market, facts, states, tape, days, prior):
        portion = tape[prior:prior+len(days)]
        if [d for d, _ in portion] != days:
            raise ValueError("different dates")
        expected = self.sources[str(days[0]), str(days[-1])]
        catalog = next(iter(states.values())).book.universe
        events, digest = income.read_events(con, portion)
        ratios, counts, scores = income.observations(portion, catalog, market[0], events)
        if (
            digest != expected["events_sha256"] or counts != expected["classified"]
            or scores != expected["scores_sha256"] or set(ratios) != set(days)
            or any(d in self.history and ratios[d] != self.history[d] for d in days)
        ):
            raise ValueError("different income observations")
        self.history.update(ratios)
        prefix = tape[:prior+len(days)]
        plans = paired.strategies(prefix)
        for d, row in income.schedules(prefix, self.history).items():
            if plans[60, 0][d]["trend"] != row["trend"]:
                raise ValueError("different trend schedule")
            plans[60, 0][d]["entry"] = row["entry"]
        fresh.advance_accounts(con, market, facts, states, plans, days, prior)
        if income.read_events(con, portion)[1] != digest:
            raise ValueError("changed distribution data")

    def reconcile(self, label, days, states, past, anchor):
        earlier = self.record["periods"][label]
        controls = {k: v for k, v in states.items() if k[2] != "entry"}
        rows = attribution.observed(label, days, controls, past, anchor)
        entries = {
            (60, r["offset"], "entry", r["mode"]): r["row"]["row_sha256"]
            for r in earlier["accounts"] if r["name"] == "entry"
        }
        if (
            len(rows) != 960 or len(entries) != 240 or entries.keys() | rows.keys() != states.keys()
            or earlier["calendar_sha256"] != replay.digest(days)
        ):
            raise ValueError("missing accounts or changed calendar")
        ends = carry.month_ends(days)
        for key, expected in entries.items():
            row = states[key].outcome(days, days[key[1]::60], ends)
            if replay.digest(row) != expected:
                raise ValueError("changed income account")
            rows[key] = row
        records = []
        for key, state in states.items():
            clock, i, name, mode = key
            row = rows[key]
            records.append(dict(
                interval=clock, offset=i, first_signal=days[i], name=name, mode=mode,
                row_sha256=replay.digest(row), **ledger(state.book.daily, days, row),
            ))
        return dict(
            start=days[0], end=days[-1], sessions=len(days), full_months=len(ends)-2,
            calendar_sha256=replay.digest(days), accounts=records,
        )


def run():
    raw = (Path("data/backtests") / windows.ARCHIVE).read_bytes()
    record = paired.risk.read_archive(raw, windows.SHA256)
    if record["version"] != fresh.VERSION or record["anchor_sha256"] != attribution.SHA256:
        raise ValueError("different income anchor")
    audit = Audit(record)
    anchor, past, days, periods = attribution.replay_windows(accounts, audit.advance)
    if len(days) != 2210 or set(audit.history) != set(days):
        raise ValueError("unverified sample")
    return dict(
        version=VERSION, research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False, lag=LAG, annualizer=YEAR,
        alternative_rate=RATE, rf=0, matched_sha256=attribution.SHA256,
        income_sha256=windows.SHA256, previous_sha256=paired.ANCHOR,
        periods={
            label: audit.reconcile(label, calendar, states, past, anchor)
            for label, (calendar, states) in periods.items()
        },
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
