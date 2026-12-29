"""Independent integer allocation oracles for up to four fixed execution prices."""

from itertools import combinations_with_replacement

import pytest

from scripts.research.trade_size_bounds import matches_prints


def test_exhaustive_extra_shares_at_all_available_prices():
    for k in range(1, 5):
        for prices in combinations_with_replacement(range(1, 9), k):
            possible = {sum(prices)}
            for extra in range(8):
                for amount in range(min(possible)-1, max(possible)+2):
                    assert matches_prints(list(prices), k+extra, amount) == (amount in possible)
                possible = {value + p for value in possible for p in prices}


def test_two_different_interior_prices_are_both_needed():
    # Extra cost is 4+6. Neither 1 nor 11 combined with a single other price works.
    for prices in ([4, 11, 1, 6], [6, 1, 11, 4]):
        assert matches_prints(prices, 6, 32)
        assert not matches_prints(prices, 6, 33)
    assert matches_prints([11, 10, 13, 11], 5, 56)


def test_allocation_does_not_enumerate_share_counts_or_price_ticks():
    prices = [10**13+7, 10**15+37, 1, 10**14+21]
    sizes = [10**14+13, 10**15+19, 10**15+29, 10**14+31]
    amount = sum(p * n for p, n in zip(prices, sizes, strict=True))
    assert matches_prints(prices, sum(sizes), amount)
    assert not matches_prints(prices, sum(sizes), sum(prices) + sum(sizes) - 3)
    assert not matches_prints([3*p for p in prices], sum(sizes), 3*amount+1)


@pytest.mark.parametrize(("prices", "shares", "amount"), [
    ([], 1, 1), ([1]*5, 5, 5), ([1, 1], 1, 1), ([10], 2, 21),
    ([True], 1, 1), ([1], True, 1), ([1], 1, 1.0), ([0], 1, 1), ([1], 0, 1),
])
def test_malformed_execution_sizes_or_prices_fail_closed(prices, shares, amount):
    assert not matches_prints(prices, shares, amount)
