"""Reconcile dividend tax on unchanged fills and separately replay constrained buying power."""

import json
from decimal import Decimal as D

from app.backtest.cash_fees import research_costs
from scripts.research import (
    attribute_main_board_returns as original,
    main_board_tax_account as ledger,
    match_main_board_starts as paired,
    measure_main_board_sharpe as sharpe,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)

VERSION = "main-board-realized-cash-tax-v1"


def make(catalog):
    return {
        (clock, i, "trend", mode, post): ledger.create(mode, catalog, post=post)
        for clock in (20, 60) for i in range(60)
        for mode in original.MODES for post in (False, True)
    }


def example_lines(book):
    for day, _, _, _, slices in book.notes:
        for symbol, acquired, shares, basis, rate, tax in slices:
            yield dict(
                day=day, symbol=symbol, acquired=acquired, shares=shares,
                basis=basis, rate=rate, tax=tax,
            )


def difference(old, new, shadow, actual):
    """Hold the old fills constant. A negative tax difference is a saving in the stress arm."""
    direct = D(shadow["tax"])-D(shadow["withheld_on_payment"])
    change = D(new["final"])-D(old["final"])
    if D(actual["withheld_on_payment"]):
        raise ValueError("duplicate withholding in the post-tax account")
    return dict(
        fixed_debit=direct, difference=change, residual=change+direct,
        grants=bool(shadow["grant_events"] or actual["grant_events"]),
    )


def summarize(label, days, states, past, anchor):
    old_states = {key[:-1]: s for key, s in states.items() if not key[-1]}
    previous = original.observed(label, days, old_states, past, anchor)
    accounts, examples = [], {}
    ends = carry.month_ends(days)
    for key, base in sorted(previous.items()):
        clock, i, _, mode = key
        old = old_states[key].book
        state = states[*key, True]
        new = state.book
        row = state.outcome(days, days[i::clock], ends)
        item = dict(
            interval=clock, offset=i, mode=mode, first_signal=days[i],
            prior_sha256=replay.digest(base), outcome_sha256=replay.digest(row),
            prior_block=base.get("blocked"), **sharpe.ledger(new.daily, days, row),
        )
        if "total" in base:
            item["shadow"] = old.reconciliation()
        if "total" in row:
            item["actual"] = new.reconciliation()
            item.update({k: row[k] for k in (
                "final", "exposure", "trades", "turnover", "flat_days", "mean_budget",
                "orders_sha256", "trades_sha256",
            )})
            item["friction"] = row["costs"]["friction"]
            if mode == "base" and clock == 60:
                for receipt in example_lines(new):
                    k = str(int(receipt["rate"]*100))
                    if k not in examples:
                        examples[k] = dict(offset=i, **receipt)
        if "total" in base and "total" in row:
            item["bridge"] = difference(base, row, item["shadow"], item["actual"])

            def fills(b):
                return [
                    (t.symbol, t.trade_date, t.side, t.quantity, t.fill_price, t.commission)
                    for t in b.trades
                ]

            same = fills(old) == fills(new)
            item["bridge"]["unchanged_fills"] = same
            if same and item["bridge"]["residual"]:
                raise ValueError("unchanged fills did not reconcile to the cent")
        accounts.append(item)
    if len(accounts) != 480:
        raise ValueError("incomplete matched account run")
    return dict(
        start=days[0], end=days[-1], sessions=len(days), calendar_sha256=replay.digest(days),
        accounts=accounts, sale_examples=examples,
    )


def run():
    sources = {}

    def advance(con, market, facts, states, tape, days, prior):
        dates = ledger.verify_missing_dates(con, days, market[0])
        key = str(days[0])
        if dates != sources.setdefault(key, dates):
            raise ValueError("payment evidence changed")
        plans = paired.strategies(tape[:prior+len(days)])
        for (clock, offset, name, _, _), state in states.items():
            weights = paired.scheduled(plans, clock, offset, name, days, prior)
            state.step(con, market, days, weights, facts)

    anchor, past, _, windows = original.replay_windows(make, advance)
    return dict(
        research_only=True, ex_post=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, version=VERSION, anchor_sha256=original.SHA256,
        settlement="previous_close_proxy_ex_close_or_suspension_release_sell_close_fifo",
        cash_only=True, market_cash_evidence=sources,
        costs=[research_costs(stress=s).contract() for s in (False, True)],
        periods={
            label: summarize(label, calendar, states, past, anchor)
            for label, (calendar, states) in windows.items()
        },
        **{k: anchor[k] for k in (
            "ranks_sha256", "market_sha256", "release", "status_sha256", "catalog_sha256",
            "suspensions",
        )},
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
