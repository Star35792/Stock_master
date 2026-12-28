import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from scripts.research import challenge_small_etf_flexible as f

m, target, book = f.m, f.target, f.book


def sample(mode="base", offset=2):
    days = [m.MATCHED+timedelta(days=i) for i in range(48)]
    bars = {
        s: [SimpleNamespace(
            symbol=s, trade_date=d, security_type="etf", is_suspended=False, adjust_type="none",
            open=p, close=p, limit_down=p*D(".90"), limit_up=p*D("1.10"), amount=D("5000000"),
        ) for d in days] for s, p in zip(m.SYMBOLS, map(D, ("5", "80", "2")), strict=True)
    }
    events = [m.ResearchCashDividend(m.STOCK, *days[5:8], D(".050"))]
    tape = book.Tape(days, days, bars, events, [], mode)
    plans = {
        days[offset+i*20]: target.alternatives(m.FIXED["equal"], flags)
        for i, flags in enumerate(((True,)*3, (False,)*3, (True, False, False)))
    }
    return tape, plans


@pytest.mark.parametrize("mode, delayed", [("base", 0), ("delay", 3)])
def test_cash_clock_starts_at_executable_open_and_records_delayed_exits(mode, delayed):
    t, plans = sample(mode)
    tape = target.schedule(t, plans, "D", 2)
    row, moves = f.account(tape, "D", plans)
    assert row["zero_reviews"] == row["full_reviews"] == 1 and row["reviews"] == 3
    assert row["waiting"] == 3 and row["positive_flat"] == 0
    assert row["zero_flat"] == 20-delayed and row["zero_still_held"] == delayed
    assert row["flat_days"] == 23-delayed
    # At the close, fees and the 10% purchase ceiling bind on the last leg.
    # At the open, fills use the observed price and leave the difference in cash.
    assert row["min_cash"] == D("4617.05" if mode == "base" else "4659.50")
    assert row["cash_clipped"] == 1
    assert row["cash_clipped_by_fund"][m.GOLD] > 0
    assert moves.price == 0 and moves.income == 3300*D(".050")
    assert moves.final == m.CASH + moves.income-row["friction"]


def test_wholly_uninvested_paths_and_positive_but_sub_lot_are_distinct():
    t, plans = sample()
    for allowed in (False, True):
        for d in plans:
            plans[d] = target.alternatives(
                (D(".001"), D(".748"), D(".001")),
                (allowed, False, False),
            )
        tape = target.schedule(t, plans, "D", 2)
        row, flows = f.account(tape, "D", plans)
        assert row["positive_flat"] == (45 if allowed else 0)
        assert row["zero_flat"] == (0 if allowed else 45)
        assert row["sub_lot"] == (3 if allowed else 0)
        assert row["flat_days"] == 48 and row["trades"] == 0
        assert flows.final == 50000 and not flows.friction and not flows.income


def test_limit_rejection_and_empty_holdings_do_not_look_like_a_zero_target():
    t, plans = sample()
    for x in t.bars.values():
        x[3].open = x[3].limit_up
    row, _ = f.account(target.schedule(t, plans, "D", 2), "D", plans)
    assert row["blocked"] == 3 and row["positive_flat"] == 20 and row["zero_flat"] == 20
    assert row["waiting"] == 3 and row["flat_days"] == 43


def test_cumulative_attribution_with_different_position_sizes_and_empty_subperiod():
    def make(parts, income, friction):
        price = sum(x for _, _, x in parts)
        return f.Movements(parts, price, income, friction, m.CASH+price+income-friction)
    left = make([(1, D(100), D(10)), (1, D(), D())], D(3), D(5))
    right = make([(1, D(200), D(10)), (1, D(300), D(-15))], D(1), D(8))
    gap = f.decomposition(left, right)
    assert gap == dict(equal_amount=5, amount_gap=10, income=2, saved=3)
    assert sum(gap.values()) == left.final-right.final
    with pytest.raises(ValueError, match="interval"):
        f.decomposition(left, replace(right, parts=[(2, D(), D(1))]))
    with pytest.raises(ValueError, match="final"):
        f.decomposition(left, replace(right, final=right.final+1))


def test_transaction_income_and_intraday_marks_reconcile_or_raise():
    t, plans = sample()
    t.bars[m.GOLD][3].open = D("1.995")
    t.bars[m.BOND][4].close = D("81")
    tape = target.schedule(t, plans, "C", 2)
    raw = book.execute(tape)
    moves = f.movements(tape, raw)
    shares = next(x.quantity for x in raw.trades if x.symbol == m.GOLD)
    assert moves.parts[7][2] == shares*D(".005")
    assert moves.parts[9][2] > 0 and moves.parts[10][2] == -moves.parts[9][2]
    t.bars[m.GOLD][3].open = D("2")
    with pytest.raises(ValueError, match="daily"):
        f.movements(tape, raw)


def test_cent_tie_is_rounded_once_after_matching_notional():
    a = f.Movements([(1, D(28000), D(".10"))], D(".10"), D(), D(), D("50000.10"))
    b = f.Movements([(1, D(1400), D(0))], D(), D(), D(), m.CASH)
    assert f.decomposition(a, b)["equal_amount"] == D(".01")
    assert f.decomposition(b, a)["equal_amount"] == D("-.01")
    assert f.decomposition(a, b)["amount_gap"] == D(".09")


def test_free_cash_is_net_of_reservations_and_shocks_are_independent():
    raw = SimpleNamespace(
        positions=[SimpleNamespace(symbol=m.BOND, trade_date=2, market_value=D(30000))],
        equity_curve=[
            book.EquitySnapshot(1, D(50000), D(), D(50000)),
            book.EquitySnapshot(2, D(12000), D(37000), D(49000)),
            book.EquitySnapshot(3, D(48000), D(), D(48000)),
        ],
        closing_opening_orders={
            1: [SimpleNamespace(order=SimpleNamespace(reserved_cash=D("49998.85")))],
            2: [], 3: [],
        },
    )
    result = f.balance_checks(raw)
    assert result["min_after_orders"] == D("1.15")
    assert result["max_bond"] == D(30000)/49000
    assert result["bond_haircut_dd"] == D(".08")
    assert result["all_haircut_dd"] == D(".094")
    raw.closing_opening_orders[1][0].order.reserved_cash = D(50001)
    with pytest.raises(ValueError, match="free cash"):
        f.balance_checks(raw)


def test_all_control_fields_checked_and_no_lookahead_in_sizing():
    t, plans = sample()
    tape = target.schedule(t, plans, "A", 2)
    raw = book.execute(tape)
    expected, _ = f.cadence.replay(tape)
    expected = json.loads(json.dumps(expected, default=str))
    row = f.replay(t, 2, plans, expected, False)
    assert row["accounts"]["A"]["reviews"] == 3
    assert all(sum(v.values()) == row["accounts"]["D"]["final"]-row["accounts"][n]["final"]
               for n, v in row["attribution"].items())
    with pytest.raises(ValueError, match="reproduce"):
        f.account(tape, "A", plans, dict(expected, trades=-1))
    t.bars[m.STOCK][3].open = D("5.05")
    assert book.execute(tape).frozen_opening_orders[:3] == raw.frozen_opening_orders[:3]
