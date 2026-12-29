"""Realized 20-session returns signed by peer-relative changes in turnover."""

from collections import defaultdict
from datetime import UTC, date, datetime
from itertools import pairwise

from app.utils.trading_session import session_settle_at
from scripts.research import (
    stock_candle_snapshot as candles,
    stock_path_snapshot as market,
    stock_peer_window as peers,
    stock_reference_price as rates,
    stock_session_returns as sessions,
)
from scripts.research.observation_precision import value24
from scripts.research.stock_candles import _invalid

VERSION = "stock_peer_turnover_v1"
WINDOW, HISTORY = 20, 22
OFFSETS = {"close_return": 0, "daytime": 0, "overnight": 1}


def _stock(proof, rows, valuations, issue, audit_time):
    valid = [peers._checked(c) for c in rows]
    moves, gaps = sessions.decompose(valid)
    native, proxy, times, evidence = {}, {}, {}, []
    native_gaps, proxy_gaps = defaultdict(list), defaultdict(list)
    for candle in valid:
        row = candle.row
        day = row.day
        layer, matches = valuations.get((proof["symbol"], day), (None, []))
        evidence.append((day, layer, matches))
        if _invalid(candle):
            continue
        try:
            native[day] = rates._turnover(row.turnover_pct)
        except market.InputIssue as exc:
            native_gaps[str(exc)].append(day)
        if not issue:
            try:
                proxy[day], times[day] = rates._proxy(
                    day, row.close, int(row.volume), matches, audit_time,
                )
            except market.InputIssue as exc:
                proxy_gaps[str(exc)].append(day)
    details = dict(
        **proof, price_gaps=gaps, native_gaps=dict(native_gaps),
        proxy_gaps=None if issue else dict(proxy_gaps),
        proxy_latest_observed_at=max(times.values(), default=None),
        proxy_late_dates=[d for d, t in times.items() if t > session_settle_at(d)],
        valuation_sha256=market._digest([issue, evidence, dict(proxy_gaps)]),
    )
    return details, moves, native, proxy


def _summaries(changes, returns):
    columns = list(zip(*changes.values(), strict=True))
    means = [sum(xs)/len(xs) for xs in columns]
    results = []
    for symbol, deltas in changes.items():
        signs = [(x > m) - (x < m) for x, m in zip(deltas, means, strict=True)]
        values = returns[symbol]
        signed = sum(sign*x for sign, x in zip(signs, values, strict=True))
        results.append(dict(
            symbol=symbol, above=signs.count(1), below=signs.count(-1), equal=signs.count(0),
            mean_return=value24(sum(values)/WINDOW),
            signed_mean=value24(signed/WINDOW),
            last_change=value24(deltas[-1]), last_sign=signs[-1],
        ))
    return dict(last_sample_mean_change=value24(means[-1]), results=results)


def _panel(days, series, turnover, component, offset, issue):
    dates = days[-WINDOW:]
    result = dict(
        first_target=dates[0], target_shortfall=WINDOW-len(dates),
        turnover_lag=offset, calendar_shortfall=max(0, WINDOW+1+offset-len(days)),
        last_turnover_date=days[-1-offset] if len(days) > offset else None,
        missing_return_dates={}, unusable_change_targets={},
    )
    changes, returns = {}, {}
    for symbol, moves in series.items():
        obs = turnover[symbol]
        diffs = {b: obs[b]-obs[a] for a, b in pairwise(days) if a in obs and b in obs}
        xs = [diffs.get(days[i-offset]) if i > offset else None
              for i in range(len(days)-len(dates), len(days))]
        ys = [getattr(p, component) for p in moves[-WINDOW:]]
        changes[symbol], returns[symbol] = xs, ys
        result["missing_return_dates"][symbol] = [
            d for d, v in zip(dates, ys, strict=True) if v is None
        ]
        result["unusable_change_targets"][symbol] = [
            d for d, v in zip(dates, xs, strict=True) if v is None
        ]
    if (issue or result["calendar_shortfall"] or any(result["missing_return_dates"].values())
            or any(result["unusable_change_targets"].values())):
        return dict(**result, status="blocked", blocker=issue or "incomplete_panel", results=[])
    return dict(**result, status="ok", blocker=None, **_summaries(changes, returns))


def _basis(days, series, turnover, issue=None):
    components = {
        key: _panel(days, series, turnover, key, lag, issue) for key, lag in OFFSETS.items()
    }
    return dict(status=peers.status(p["status"] for p in components.values()), **components)


def _scope():
    return dict(
        version=VERSION, window=WINDOW, research_only=True, diagnostic_only=True, ex_post=True,
        execution_eligible=False, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, adjust_type="none", universe="fixed_user_sample",
        native_basis="market.daily_bar.turnover_rate / 100",
        proxy_basis="volume / matched research.valuation_history.free_shares_a",
    )


def snapshot(db, ref, layers, release):
    peers.check_sample(ref, 2, HISTORY)
    audit = datetime.now(UTC)
    valuations, issue, valuation_layers = rates._load_shares(db, ref, release)
    series, native, proxy, inputs = {}, {}, {}, []
    for proof, rows in candles.candle_windows(
        db, ref, layers, release, VERSION, include_turnover=True,
    ):
        s = proof["symbol"]
        details, series[s], native[s], proxy[s] = _stock(proof, rows, valuations, issue, audit)
        inputs.append(details)
    if list(series) != ref.symbols:
        raise market.InputIssue("inconsistent_peer_membership")
    panels = dict(
        native=_basis(ref.days, series, native),
        turnover_proxy=_basis(ref.days, series, proxy, issue),
    )
    return dict(
        **_scope(), as_of=ref.days[-1], start=ref.days[0], release=release,
        layers=[p.parents[1].name for p in layers], valuation_layers=valuation_layers,
        valuation_issue=issue, calendar_shortfall=HISTORY-len(ref.days),
        calendar_sha256=market._digest(ref.days), inputs_sha256=market._digest([VERSION, inputs]),
        status=peers.status(p["status"] for p in panels.values()), inputs=inputs, panels=panels,
    )


def read(as_of: date, symbols: list[str], release: str | None = None):
    if len(symbols) < 2:
        raise market.InputIssue("too_few_peers")
    return candles.read_window(
        as_of, symbols, release, history=HISTORY, build=snapshot, require_full_days=True,
    )


def main(argv=None):
    return peers.run(__doc__, read, _scope, argv)


if __name__ == "__main__":
    raise SystemExit(main())
