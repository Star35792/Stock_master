from datetime import date, datetime, timedelta
from decimal import Decimal as D

from scripts.research import challenge_stock_factor_increment as increment
from scripts.research.challenge_stock_factor_increment import SHANGHAI, Signals


def test_measure_respects_horizon_and_three_session_order_limit():
    dates = tuple(date(2026, 9, 24) + timedelta(days=i) for i in range(5))
    prices = dict.fromkeys(dates, (D("10"), D("9.80"), D("9.95")))
    prices[dates[-1]] = (D("10"), D("9.20"), D("9.40"))
    assert increment._measure(dates, prices, set(), D("9.50")) == (D("-0.06"), False)
    assert increment._measure(dates[:1], prices, {dates[1]}, D("10")) == (D("-0.005"), True)
    assert increment._measure(dates, prices, {dates[1]}, D("10")) is None


def test_future_data_never_replaces_ranked_stock_and_missing_short_group_stays_blank(monkeypatch):
    start = date(2026, 9, 24)
    horizon = tuple(start + timedelta(days=i) for i in range(5))
    symbols = [f"60000{i}.SH" for i in range(6)]
    signals = [Signals(s, D(10), D(6 - i), D(i), D(50_000_000), D(9), D("9.9"))
               for i, s in enumerate(symbols)]
    evidence = {
        s: [(None, None, None, None, None, 2 if i else 1, 1 if i else 2)]
        for i, s in enumerate(symbols)
    }
    monkeypatch.setattr(increment, "_sessions", lambda *args: (start - timedelta(days=1),))
    monkeypatch.setattr(increment, "_signal_pool", lambda *args: (signals, evidence, 0, 0))
    monkeypatch.setattr(increment, "_future_sessions", lambda *args: horizon)

    def read_labels(db, eligible_symbols, forward, as_of):
        assert eligible_symbols == tuple(symbols[1:])
        prices = {s: dict.fromkeys(horizon, (D(10), D(9), D(10))) for s in symbols[2:]}
        return prices, {symbols[2]: {horizon[-1]}}

    monkeypatch.setattr(increment, "_label_prices", read_labels)
    rows = increment.compare_window(None, start, datetime(2026, 11, 28, tzinfo=SHANGHAI))
    first, fifth = [row for row in rows if row["group"] == "双因子"]
    assert first["names"] == fifth["names"] == tuple(symbols[1:5])
    assert first["known"] == 3 and fifth["known"] == 2
    assert first["event_affected"] == 0 and fifth["event_affected"] == 1
    assert first["average"] is None and fifth["average"] is None
    assert fifth["touch_known"] == fifth["touched"] == 3
    benchmark = next(row for row in rows if row["group"] == "全池等权")
    assert benchmark["known"] == 4 and benchmark["selected"] == 5
    assert benchmark["average"] == D(0)
