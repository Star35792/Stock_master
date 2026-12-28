from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from itertools import product
from types import SimpleNamespace

import pytest

from scripts.research import small_etf_flexible_targets as f

m = f.m
EQUAL = m.FIXED["equal"]


def sample():
    days = [m.MATCHED+timedelta(days=i-60) for i in range(65)]
    bars = {
        s: [SimpleNamespace(symbol=s, trade_date=d, close=D("100.00")) for d in days]
        for s in m.SYMBOLS
    }
    data = m.Market(days, bars, [])
    weights = dict.fromkeys(days[60:], EQUAL)
    return data, weights


def test_all_masks_conserve_unfiltered_budget_and_never_redistribute_a_veto():
    for flags in product([False, True], repeat=3):
        choices = f.alternatives(EQUAL, flags)
        a, b, c, d, e = (choices[n] for n in f.RULES)
        assert a.weights == EQUAL and sum(c.weights) == 1
        assert b.weights == tuple(w*flag for w, flag in zip(EQUAL, flags, strict=True))
        assert d.weights == tuple(w*flag for w, flag in zip(c.weights, flags, strict=True))
        assert sum(e.weights) == sum(d.weights)
        if all(flags) or not any(flags):
            assert d == e
        else:
            assert min(e.weights) > 0 and min(d.weights) == 0
    with pytest.raises(ValueError, match="mix"):
        f.alternatives((D(".3"),)*3, (True,)*3)
    with pytest.raises(ValueError, match="total"):
        f.distribute((F(1, 3), F(), F()))


def test_exact_growth_tie_and_one_step_rolling_cut():
    data, weights = sample()
    bars = data.bars[m.STOCK]
    bars[1].close = D("99.999")
    bars[2].close = D("100.001")
    bars[60].close = D(100)
    data.bars[m.BOND][60].close = D("99")
    data.actions.append(SimpleNamespace(symbol=m.BOND, ex_date=m.MATCHED, cash_per_share=D(1)))
    data.bars[m.GOLD][60].close = D("100.001")
    plans = f.generate(data, weights)
    assert list(plans) == data.days[60:]
    assert plans[m.MATCHED]["B"].weights == (0, 0, D(".25"))
    assert plans[data.days[61]]["B"].weights == (D(".25"), D(".25"), 0)
    assert not plans[data.days[62]]["D"].weights[0]
    data.actions.append(data.actions[0])
    with pytest.raises(ValueError, match="ambiguous"):
        f.generate(data, weights)


def test_unseen_later_close_and_distribution_leave_every_prior_target_unchanged():
    data, weights = sample()
    original = f.generate(data, weights)
    data.bars[m.STOCK][-1].close = D("180")
    data.actions.append(SimpleNamespace(
        symbol=m.BOND, ex_date=data.days[-1], cash_per_share=D(".002"),
    ))
    updated = f.generate(data, weights)
    assert all(original[d] == updated[d] for d in data.days[60:-1])
    assert original[data.days[-1]]["D"] != updated[data.days[-1]]["D"]
    with pytest.raises(ValueError, match="unmatched"):
        f.generate(data, {})
