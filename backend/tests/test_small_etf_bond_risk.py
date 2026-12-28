from decimal import Decimal as D
from statistics import pstdev
from types import SimpleNamespace as Entry

import pytest

from scripts.research import check_small_etf_bond_risk as risk


def test_price_decline_offset_on_ex_date_only():
    company = Entry(symbol=risk.m.BOND, ex_date=3, cash_per_share=D(10))
    other = Entry(symbol=risk.m.STOCK, ex_date=3, cash_per_share=D(1))
    bars = [
        Entry(symbol=risk.m.BOND, trade_date=d, close=D(close))
        for d, close in enumerate(["100", "100", "90", "99", "99"], 1)
    ]
    data = Entry(days=[1, 2, 3, 4, 5], actions=[company, other], bars={risk.m.BOND: bars})
    assert risk.returns(data) == [0, 0, D(".1"), 0]
    company.ex_date = 4
    assert risk.returns(data) == [0, D("-.1"), D(109)/90-1, 0]
    data.actions.append(company)
    with pytest.raises(ValueError, match="ambiguous"):
        risk.returns(data)
    data.actions.clear()
    bars[0].trade_date = 2
    with pytest.raises(ValueError, match="unaligned"):
        risk.returns(data)


def test_first_threshold_is_rank_189_of_prior_values_not_including_current():
    values = [D(i*i)/1000000 for i in range(1, 314)]
    assert not risk.signals(values[:311])
    score = risk.signals(values)
    assert list(score) == [312, 313]
    assert score[312] == (pstdev(values[252:312]), pstdev(values[188:248]), True)
    assert score[313] == (pstdev(values[253:313]), pstdev(values[189:249]), True)
    with pytest.raises(ValueError, match="return"):
        risk.signals([D("-1")])


def test_ties_are_ordinary_and_future_changes_only_labels_at_cut():
    prior = [D(0)]*312
    future = [D(0)]*20
    original = risk.signals(prior+future)
    assert original[312] == (0, 0, False)
    assert risk.loss(future) == 0
    future[0] = D("-.2")
    revised = risk.signals(prior+future)
    assert risk.signals(prior)[312] == revised[312] == original[312]
    assert revised[313][2] and risk.loss(future) == D(".2")


def test_drawdown_starts_at_decision_close_and_tracks_new_peaks():
    assert risk.loss([D("-.15")]+[D(".1")]*19) == D(".15")
    assert risk.loss([D(1), D("-.2"), D("-.25")]+[D()]*17) == D(".4")
    with pytest.raises(ValueError, match="full"):
        risk.loss([D()]*19)
    with pytest.raises(ValueError, match="future"):
        risk.loss([D()]*19+[D(-1)])


def test_segment_drops_crossing_or_unmatured_labels_without_imputing_gaps():
    days = list(range(472))
    scores = {i: (D(), D(), i >= 332) for i in days}
    labels = {i: D(i)/10000 for i in days if i+20 < 372 or 372 <= i < 452}
    first = risk.segment(days, scores, labels, 312, 372)
    last = risk.segment(days, scores, labels, 372, 472)
    assert (first["last"], first["final_label"]) == (351, 371)
    assert (last["first"], last["last"], last["final_label"]) == (372, 451, 471)
    assert first["signals"] == 40 and first["larger"] == 20
    assert first["median"] == D(".002")
    assert all(v["rest"] == v["high"] == 1 for v in first["offsets"])
    assert last["signals"] == 80 and last["comparable"] == 0
    assert last["median"] is None and last["daily"]["rest_loss"] is None
    with pytest.raises(ValueError, match="segment"):
        risk.segment(days, scores, labels, 450, 470)
