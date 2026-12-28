from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import small_etf_market as m


def test_calendar_and_raw_binding():
    day = m.START
    bar = Row(
        trade_date=day, symbol=m.STOCK, security_type="etf", adjust_type="none",
        is_suspended=False, selected_raw_id=1, quality_status="trusted", is_suspect=False,
        volume=1, amount=D(1), low=D(".999"), high=D("1.003"), open=D(1), close=D(1),
    )
    m.validate_bars([bar], m.STOCK, [day])
    for key, bad in (
        ("trade_date", m.END), ("symbol", m.BOND), ("security_type", "stock"),
        ("adjust_type", "qfq"), ("is_suspended", True), ("selected_raw_id", None),
        ("quality_status", "unknown"), ("is_suspect", True), ("volume", 0), ("amount", 0),
        ("open", D("1.0001")), ("close", 1.0), ("high", D(".999")), ("low", D()),
    ):
        with pytest.raises(ValueError):
            m.validate_bars([Row(**(vars(bar) | {key: bad}))], m.STOCK, [day])
    with pytest.raises(ValueError):
        m.validate_bars([bar, bar], m.STOCK, [day, day])


def synthetic():
    days = [m.START+timedelta(days=i) for i in range(65)]
    bars = {
        s: [
            Row(trade_date=d, close=D(100 if s != m.BOND else 130) + D(i % 2) * (j+1))
            for i, d in enumerate(days)
        ] for j, s in enumerate(m.SYMBOLS)
    }
    return m.Market(days, bars, [])


def test_inverse_volatility_uses_trailing_returns_and_lots_only_for_diagnostic():
    data = synthetic()
    before = m.inverse_risk(data)
    assert list(before) == data.days[60:]
    assert all(x > y > z > 0 for x, y, z in before.values())
    summary = m.summary(data, before)
    assert summary["symbols"][m.BOND]["over_quarter"] == 65
    assert summary["symbols"][m.STOCK]["over_quarter"] == 0
    assert m.FIXED["equal"] == (D(".25"),)*3
    assert sum(m.FIXED["equal"]) == sum(m.FIXED["equity75"]) == D(".75")
    assert all(sum(w) <= m.BUDGET for w in m.FIXED.values())
    data.bars[m.STOCK][-1].close *= 2
    after = m.inverse_risk(data)
    assert all(after[d] == before[d] for d in data.days[60:-1])
    assert after[data.days[-1]][0] < before[data.days[-1]][0]
    with pytest.raises(ValueError):
        m.summary(data, dict.fromkeys(before, m.FIXED["equity75"]))


def test_ex_cash_on_effective_day_only():
    data = synthetic()
    past, ex = data.days[-2:]
    before = m.inverse_risk(data)
    data.actions.append(m.ResearchCashDividend(
        m.STOCK, past, ex, ex+timedelta(days=1), D(1),
    ))
    data.bars[m.STOCK][-1].close -= 1
    assert m.inverse_risk(data) == before
    data.actions.clear()
    no_cash = m.inverse_risk(data)
    assert no_cash[ex] != before[ex] and no_cash[past] == before[past]


def test_zero_variance_and_calendar_gaps_rejected():
    data = synthetic()
    data.bars[m.GOLD][-1].trade_date = m.END
    with pytest.raises(ValueError, match="unaligned"):
        m.inverse_risk(data)
    data = synthetic()
    for bar in data.bars[m.BOND]:
        bar.close = D(100)
    with pytest.raises(ValueError, match="undefined"):
        m.inverse_risk(data)


def test_equal_variances_preserve_one_whole_lot():
    data = synthetic()
    for s, scale in zip(m.SYMBOLS, (D(1), D(8), D(".5")), strict=True):
        for i, bar in enumerate(data.bars[s]):
            bar.close = scale * (D("12.500") + (i % 2)*D(".008"))
    weights = m.inverse_risk(data)[data.days[60]]
    assert weights == m.FIXED["equal"]
    assert D(40000)*weights[1] // (D(100)*m.LOT) == 1
