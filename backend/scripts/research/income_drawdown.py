"""Post-hoc F versus H drawdown attribution. No order generation or parameter search."""

import json
from collections import defaultdict
from datetime import date
from decimal import Context, Decimal as D, localcontext
from statistics import mean, median

import duckdb

from app.backtest import TargetWeightSignal
from app.backtest.cash_fees import money
from scripts.research import (
    income_report as report,
    income_study as study,
    lake_inputs,
    lake_market,
    main_board_eligibility,
    mixed_account_market as venue,
    mixed_account_metrics as metrics,
    replay_dynamic_stock_pool as replay,
    small_stock_account,
)
from scripts.research.mixed_account_pairs import OFFSETS
from scripts.research.mixed_cash_account import INITIAL


def _marks(row, days, market):
    """Reconstruct only verified one-purchase, constant-share, unsold positions."""
    stocks = row["observation"]["stocks"]
    if (
        not days
        or len(days) != row["observations"]
        or row["grants"]
        or D(row["tax"])
        or row["journal"]["exits"]
        or any(p["fills"] != 1 or p["bought"] != p["shares"] for p in stocks.values())
    ):
        raise ValueError("expected one purchase and unchanged shares")
    prices, dividends, marks, equity = {}, defaultdict(D), {}, []
    with localcontext(Context(prec=28)):
        for day in days:
            at = day.isoformat()
            session = market.day(day)
            pnl = marks[at] = {}
            for symbol, stock in stocks.items():
                if at < stock["day"]:
                    continue
                shares = stock["shares"]
                action = market.inputs.events.get(day, {}).get(symbol)
                if action:
                    if at == stock["day"] or action.kind != "cash_dividend" or action.extra_shares:
                        raise ValueError("unsupported event in drawdown attribution")
                    # Gross earned cash enters equity on the ex date, including any receivable.
                    dividends[symbol] += money(action.cash_per_share * shares)
                # Only the original ledger's verified halts can carry a prior close.
                prices[symbol] = session.mark(symbol, prices.get(symbol))
                pnl[symbol] = (
                    prices[symbol] * shares
                    + dividends[symbol]
                    - D(stock["amount"])
                    - D(stock["friction"])
                )
            equity.append(INITIAL + sum(pnl.values(), D()))
        check = metrics._drawdown(days, equity)
    if (
        replay.digest(equity) != row["equity_sha256"]
        or any(check[k] != row[k] for k in ("peak_date", "trough_date"))
        or check["drawdown"] != D(row["drawdown"])
        or not check["peak_date"]
        or any(dividends[s] != D(p["dividend"]) or pnl[s] != D(p["net"]) for s, p in stocks.items())
    ):
        raise ValueError("daily equity, dates or distributions do not match the receipt")
    return marks


def _changes(marks, window):
    before, after = marks[window["peak_date"]], marks[window["trough_date"]]
    peak = INITIAL + sum(before.values(), D())
    return {s: (n - before.get(s, D())) / peak for s, n in after.items()}


def attribute(five, eight, days, market):
    """Compare both books over F's dates first. H's own deepest interval can differ."""
    if (
        five["name"] != study.breadth.FULL
        or eight["name"] != study.HOLD
        or any(five[k] != eight[k] for k in ("first_signal", "offset", "stress", "interval"))
        or five["interval"] != 60
        or five["supplemental"]
        or eight["supplemental"]
    ):
        raise ValueError("requires matching strict F and H starts")
    f, h = _marks(five, days, market), _marks(eight, days, market)
    with localcontext(prec=64):
        left, same, right = _changes(f, five), _changes(h, five), _changes(h, eight)
        if left.keys() - same.keys() or len(left) != 5 or len(same) != 8:
            raise ValueError("expected the five shared and three additional holdings")
        common = sum(left[s] - same[s] for s in left)
        omitted = -sum(same[s] for s in same if s not in left)
        timing = sum(same.values()) - sum(right.values())
        delta = D(five["drawdown"]) - D(eight["drawdown"])
        if timing < D("-1e-23") or abs(common + omitted + timing - delta) > D("1e-23"):
            raise ValueError("unreconciled drawdown intervals")
        return dict(
            offset=five["offset"],
            common=common,
            omitted=omitted,
            timing=timing,
            delta=delta,
            five=left,
            eight_on_five_dates=same,
            eight=right,
            five_dates=[five["peak_date"], five["trough_date"]],
            eight_dates=[eight["peak_date"], eight["trough_date"]],
        )


def build():
    receipt = study.read(*study.BREADTH_REFERENCE)
    section = report.restore(receipt)["continuous"]
    names = (study.breadth.FULL, study.HOLD)
    rows = {
        (r["name"], r["stress"], r["offset"]): r
        for r in section["accounts"]
        if r["name"] in names and r["interval"] == 60 and not r["supplemental"]
    }
    if len(rows) != 80 or any("blocked" in r for r in rows.values()):
        raise ValueError("incomplete strict drawdown cohort")
    symbols = sorted({s for r in rows.values() for s in r["observation"]["stocks"]})
    with lake_market.snapshot() as snapshot:
        if snapshot != study.SNAPSHOT:
            raise ValueError("changed research snapshot")
        with duckdb.connect(
            config={"threads": 1, "memory_limit": "1200MB", "max_temp_directory_size": "0B"}
        ) as con:
            replay.prepare_market(
                con,
                lake_inputs.WarmLayerStore(),
                lake_inputs.TAG,
                date.fromisoformat(section["start"]),
                date.fromisoformat(section["end"]),
            )
            days = [
                d for (d,) in con.execute("SELECT trade_date FROM sessions ORDER BY 1").fetchall()
            ]
            if replay.digest(days) != section["calendar_sha256"]:
                raise ValueError("different drawdown calendar")
            catalog = main_board_eligibility.catalog(con)
            if catalog.sha256 != venue.paired.ranks.CATALOG:
                raise ValueError("different drawdown security catalog")
            signals = [TargetWeightSignal(days[0], s, D()) for s in symbols]
            inputs, policy = small_stock_account.inputs_for(con, signals, days)
            halts = venue.confirmed(con, inputs, days)
            market = venue.Batch(
                catalog=catalog,
                inputs=inputs,
                policy=policy,
                facts=None,
                funds=None,
                limits={},
                days=days,
                proof={},
                confirmed_halts=halts,
            )
    layers = []
    for stress in (False, True):
        pairs = [
            attribute(rows[names[0], stress, i], rows[names[1], stress, i], days, market)
            for i in OFFSETS
        ]
        layers.append(
            dict(
                stress=stress,
                accounts=pairs,
                median_delta=median(x["delta"] for x in pairs),
                averages={
                    k: mean(x[k] for x in pairs) for k in ("common", "omitted", "timing", "delta")
                },
            )
        )
    return dict(
        research_only=True,
        automatic_promotion=False,
        ex_post=True,
        packed_sha256=study.BREADTH_REFERENCE[1],
        snapshot=snapshot,
        confirmed_halts=sorted((s, str(d)) for s, d in halts),
        layers=layers,
    )


if __name__ == "__main__":
    print(json.dumps(study.encoded(build()), ensure_ascii=False, allow_nan=False))
