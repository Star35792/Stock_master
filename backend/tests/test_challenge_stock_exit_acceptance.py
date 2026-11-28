from collections import Counter
from decimal import Decimal as D

from scripts.research.challenge_stock_exit_acceptance import (
    FIRST,
    SECOND,
    challenge,
    replay_exit,
)


def test_rotation_can_breach_with_thirty_unaccepted_auctions_per_stock():
    report = challenge()
    case = report["one_lot_each"]["witnesses"]["600015.SH_rotate"]
    blocked, accepted = case["unavailable"], case["accepted"]
    failed = [row for row in blocked["attempts"] if row["outcome"] != "filled"]
    assert Counter(row["symbol"] for row in failed) == {FIRST.symbol: 30, SECOND.symbol: 30}
    assert blocked["first_breach"] == 56
    assert blocked["max_drawdown"] > D("0.35")
    assert [row["opening"] for row in blocked["attempts"] if row["outcome"] == "filled"] == [61, 62]
    assert blocked["attempts"][-1]["remaining"] == ()
    assert len(accepted["attempts"]) == 2
    assert all(row["outcome"] == "filled" and row["auction_price"] > row["ask"]
               for row in accepted["attempts"])
    assert accepted["max_drawdown"] < D("0.001")


def test_rotation_reduces_drawdown_on_a_shared_availability_tape():
    compared = challenge()["one_lot_each"]["paired_availability"]["000883.SZ"]
    assert compared["serial"]["max_drawdown"] > D("0.30")
    assert compared["rotate"]["max_drawdown"] < D("0.001")
    assert compared["serial"]["rises"] == compared["rotate"]["rises"]
    assert compared["gaps"] == {SECOND.symbol: (1, 30), FIRST.symbol: (32, 61)}
    rotated_fills = [row for row in compared["rotate"]["attempts"] if row["outcome"] == "filled"]
    assert [row["opening"] for row in rotated_fills] == [2, 31]


def test_shared_budget_uses_the_more_adverse_possible_completion_order():
    result = challenge()
    rows = {row["refusals"]: row for row in result["shared_budget_one_lot_each"]}
    assert [slot["last_open"] for slot in rows[29]["slots"]] == [37, 38]
    assert [slot["last_open"] for slot in rows[30]["slots"]] == [38, 39]
    assert rows[29]["drawdown_ceiling"] < D("0.30") < rows[30]["drawdown_ceiling"]
    assert rows[29]["slots"][-1]["symbol"] == FIRST.symbol
    rows = {row["refusals"]: row for row in result["shared_budget_two_plus_one_lot"]}
    assert rows[25]["drawdown_ceiling"] < D("0.30") < rows[26]["drawdown_ceiling"]


def test_first_attempt_uses_the_same_prior_close_in_different_future_price_paths():
    args = dict(cash=D(98000), peak=D(100000), refusals=1, rotate=True, accepted_auction=False)
    rising = replay_exit((FIRST, SECOND), rises=2, **args).attempts[0]
    falling = replay_exit((FIRST, SECOND), rises=0, **args).attempts[0]
    assert (rising.symbol, rising.ask, rising.shares) == (
        falling.symbol, falling.ask, falling.shares,
    )
    assert rising.auction_price != falling.auction_price
