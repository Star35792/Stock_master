"""Frozen H00300 diagnostics for the first completed mixed-account experiment."""

import json
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.services import csi300_history as index
from scripts.research import (
    mixed_account_metrics as metrics,
    mixed_account_pairs as pairs,
    mixed_candidate_queue as ranks,
)

VERSION = "mixed_gross_index_v1"
SOURCE = "dd9b7eb2dac57fb39259bcbfa06ac078a6d1960939c7b3e1e3b092905b564ba6"
LEVELS = "314b9e211c8da154b4673993a0015025980cf5b7cb596478f633c68ef581a780"
HISTORY = "996cb66d05d67581e8194a4f990821ec89426bd6f6682c556f2d4b282158b7de"
CAPITAL = D(50000)
ZERO = D()
SAMPLE, BLOCK = 1440, 240


def _digest(value):
    """Match the account calendar and equity digests, including Decimal scale."""
    return sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def _source(result):
    # Hash the uncompressed JSON without allocating a second archive in memory.
    state = sha256()
    encoder = json.JSONEncoder(
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    for chunk in encoder.iterencode(result):
        state.update(chunk.encode())
    if (
        state.hexdigest() != SOURCE or result["version"] != "mixed_paired_1440_v1"
        or result["plan"] != pairs.PLAN or result["names"] != list(ranks.NAMES)
        or result["metrics"] != metrics.VERSION or result["pairs_version"] != pairs.VERSION
        or result["capital"] != str(CAPITAL) or result["research_only"] is not True
        or result["ex_post"] is not True or result["pit_verified"] is not False
        or result["tradability_verified"] is not False
        or result["survivorship_bias_resolved"] is not False
        or len(result["windows"]) != SAMPLE//BLOCK
    ):
        raise ValueError("unverified first mixed-account archive")


def _history():
    path = Path(settings.metadata_db_path).resolve(strict=True)
    engine = create_engine(
        f"duckdb:///{path.as_posix()}", connect_args={"read_only": True}, hide_parameters=True,
    )
    try:
        with Session(engine) as db:
            _, totals = index.verified_history(db)
    finally:
        engine.dispose()
    if (
        index.CODE != "H00300" or index.HISTORY_HASH != HISTORY
        or len(totals) != 2210 or index.digest(totals) != LEVELS
    ):
        raise ValueError("unverified H00300 levels or lineage")
    return totals


def _trace(row, days):
    """Check the actual daily net balances before using either sleeve's exposure."""
    trace = row["trace"]
    daily = trace["daily"]
    if len(daily) != len(days):
        raise ValueError("incomplete account trace")
    equity, invested = [], []
    fund_sum = ZERO
    stock_days = fund_days = mixed_days = 0
    for day, (stamp, value, cash, stock, fund, due) in zip(days, daily, strict=True):
        value, cash, stock, fund, due = map(pairs._number, (value, cash, stock, fund, due))
        if (
            stamp != str(day) or value <= 0 or min(cash, stock, fund, due) < 0
            or cash + stock + fund + due != value or not equity and cash != CAPITAL
        ):
            raise ValueError("unreconciled daily date, stock, ETF, cash or receivable")
        equity.append(value)
        invested.append(stock+fund)
        fund_sum += fund/value
        stock_days += bool(stock)
        fund_days += bool(fund)
        mixed_days += bool(stock and fund)

    report = metrics.summarize(days, equity, invested)
    audit = row["audit"]
    fund_share = fund_sum/len(days)
    held = sum((n*pairs._number(p) for n, p in trace["holdings"].values()), ZERO)
    if (
        _digest(equity) != row["equity_sha256"]
        or _digest(report) != _digest({k: row[k] for k in report})
        or any(_digest(trace[k]) != row[k+"_actions"] for k in ("stock", "fund"))
        or held != invested[-1] or pairs._number(row["cash"]) != cash
        or sum(pairs._number(trace[k]["receivable"]) for k in ("stock", "fund")) != due
        or pairs._number(row["stock_pnl"]) + pairs._number(row["fund_pnl"]) != value-CAPITAL
        or pairs._number(row["fund_exposure"]) != fund_share
        or pairs._number(row["stock_exposure"]) != report["exposure"]-fund_share
        or [audit.get(k+"_days", 0) for k in ("stock", "fund", "mixed")]
        != [stock_days, fund_days, mixed_days]
    ):
        raise ValueError("changed account path, securities or action balances")
    return report, [m/v for m, v in zip(invested[:-1], equity[:-1], strict=True)]


def _benchmark(days, curve, weights):
    # The benchmark has interval weights, not a portfolio of closing securities.
    invested = [ZERO, *(v*w for v, w in zip(curve[1:], weights, strict=True))]
    report = metrics.summarize(days, curve, invested)
    del report["exposure"], report["flat_days"]
    return dict(
        **report, intervals=len(weights), mean_weight=sum(weights, ZERO)/len(weights),
        flat_intervals=weights.count(ZERO), path_sha256=_digest((days, curve, weights)),
    )


def _lagged(days, returns, weights):
    curve = [CAPITAL]
    for change, weight in zip(returns, weights, strict=True):
        curve.append(curve[-1]*(1+weight*change))
    return _benchmark(days, curve, weights)


def _account(row, days, returns, full):
    key = {k: row[k] for k in ("name", "interval", "supplemental", "stress", "offset")}
    if "blocked" in row:
        return dict(**key, blocked=row["blocked"], completed_closes=row["completed_closes"])
    report, weights = _trace(row, days)
    lagged = _lagged(days, returns, weights)
    excess = report["total"]-lagged["total"]
    delta = report["drawdown"]-lagged["drawdown"]
    return dict(
        **key, total=report["total"], drawdown=report["drawdown"], sharpe=report["sharpe"],
        mean_lag=lagged["mean_weight"], lagged=lagged, excess=excess,
        drawdown_delta=delta, double=excess > 0 and delta > 0,
        full_excess=report["total"]-full["total"], path_sha256=_digest(row["trace"]["daily"]),
    )


def _window(window, days, totals, *, traced):
    if (
        len(days) < 2 or len(days) != window["sessions"]
        or (str(days[0]), str(days[-1])) != (window["start"], window["end"])
        or _digest(days) != window["calendar_sha256"]
        or any(d not in totals or not totals[d].is_finite() or totals[d] <= 0 for d in days)
    ):
        raise ValueError("incomplete or misaligned H00300 calendar")
    levels = [totals[d] for d in days]
    returns = [b/a-1 for a, b in zip(levels[:-1], levels[1:], strict=True)]
    full = _benchmark(days, [CAPITAL*p/levels[0] for p in levels], [D(1)]*len(returns))
    rows = window["accounts"]
    # Recheck all actual offsets including failures, not only the rows with daily details.
    pairs.describe(rows, names=ranks.NAMES)
    accounts = []
    for row in rows:
        selected = traced and row["offset"] == 0 and not row["stress"]
        if (
            row["first_signal"] != str(days[row["offset"]])
            or ("trace" in row) != (selected and "blocked" not in row)
        ):
            raise ValueError("unexpected signal clock or trace coverage")
        if selected:
            accounts.append(_account(row, days, returns, full))
    return dict(
        start=window["start"], end=window["end"], sessions=len(days),
        calendar_sha256=window["calendar_sha256"], full=full, accounts=accounts,
        comparable=sum("blocked" not in r for r in accounts),
        blocked=sum("blocked" in r for r in accounts),
    )


def compare(result):
    """Accept the decoded JSON object. No strategy hooks, fallback data or disk output."""
    _source(result)
    totals = _history()
    days = list(totals)[-SAMPLE:]
    if (
        len(days) != SAMPLE or days[0] != date(2021, 1, 18) or days[-1] != date(2026, 12, 25)
        or result["data"]["common_calendar"] != _digest(days)
    ):
        raise ValueError("H00300 and account calendars differ")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        complete = _window(result["continuous"], days, totals, traced=True)
        windows = [
            _window(window, days[i:i+BLOCK], totals, traced=i+BLOCK == SAMPLE)
            for i, window in zip(range(0, SAMPLE, BLOCK), result["windows"], strict=True)
        ]
    return dict(
        version=VERSION, plan=pairs.PLAN, metrics=metrics.VERSION, source_sha256=SOURCE,
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, automatic_promotion=False,
        index=dict(
            code=index.CODE, dataset=index.DATASET, sessions=len(totals),
            levels_sha256=LEVELS, history_sha256=HISTORY, kind=index.FLAGS["kind"],
            cash_rate=ZERO, friction=ZERO,
        ),
        continuous=complete, windows=windows,
    )
