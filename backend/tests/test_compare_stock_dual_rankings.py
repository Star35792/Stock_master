from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.strategies import FactorScoreSpec
from scripts.research import compare_stock_dual_rankings as dual
from scripts.research.dynamic_stock_universe import VERSION, SelectionPath

D = Decimal
SYMBOLS = [f"{i:06d}.SH" for i in range(70)]
DAY = date(2025, 1, 21)


def test_unique_targets_before_sizing_and_distinct_ranking_priorities():
    first = SYMBOLS[:30]
    second = SYMBOLS[5:35]
    selected, info = dual.combine(first, second, 10)
    assert selected == set(SYMBOLS[:20])
    assert info == {"second_depth": 15, "skipped_overlap": 5}
    assert dual.combine([], second, 0)[0] == set(second[:20])
    assert dual.combine(first, [], 20)[1] == {"second_depth": 0, "skipped_overlap": 0}
    with pytest.raises(ValueError, match="primary"):
        dual.combine(first[:4], second, 5)
    with pytest.raises(ValueError, match="insufficient"):
        dual.combine(first, first[:19], 10)
    with pytest.raises(ValueError, match="allocation"):
        dual.combine(first, second, 21)


def test_independent_fallbacks_same_basket_when_both_reject_and_no_switch_without_trigger():
    a, b, fixed = SYMBOLS[:30], SYMBOLS[20:50], SYMBOLS[40:]
    all_names = set(SYMBOLS)
    both, _ = dual.select_baskets(fixed, fixed, fixed, all_names, False)
    assert all(basket == set(fixed[:20]) for basket in both.values())
    some, _ = dual.select_baskets(a, fixed, fixed, all_names, False)
    assert some["split"] == some["balanced_second"]
    normal, audit = dual.select_baskets(a, b, fixed, all_names - {SYMBOLS[0]}, False)
    assert normal["split"] == normal["style"] == set(a[:10] + b[:10])
    assert normal["long5"] == set(a[:5] + b[:15])
    assert normal["long15"] == set(a[:15] + b[:5])
    assert normal["short_fit"] == set(b[:20])
    assert normal["long"] == set(a[:20])
    assert len(normal["liquid"]) == 20 and SYMBOLS[0] not in normal["liquid"]
    assert audit["liquid"]["replacements_vs_split"] == 1
    triggered, _ = dual.select_baskets(a, b, fixed, all_names - {SYMBOLS[0]}, True)
    assert triggered.pop("style") == set(fixed[:20])
    del normal["style"]
    assert triggered == normal


def test_switch_includes_exactly_the_previous_exits_and_twenty_equal_weight_targets():
    path = SelectionPath()
    dual.append_basket(path, DAY, set(SYMBOLS[:20]))
    tomorrow = DAY + timedelta(days=1)
    dual.append_basket(path, tomorrow, set(SYMBOLS[10:30]))
    signals = [s for s in path.signals if s.signal_date == tomorrow]
    assert [(s.symbol, s.target_weight) for s in signals] == [
        *((s, D(0)) for s in SYMBOLS[:10]),
        *((s, D("0.05")) for s in SYMBOLS[10:30]),
    ]
    with pytest.raises(ValueError, match="invalid target"):
        dual.append_basket(path, DAY, set(SYMBOLS[:19] + ["000000.BJ"]))


@pytest.fixture
def history():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE sessions AS SELECT i AS seq, DATE '2025-01-01'+i::INT AS trade_date
            FROM range(22) t(i);
            CREATE TABLE panel AS
            SELECT trade_date, (x||'.SH') AS symbol, x::DECIMAL(24,10) AS liquidity_20,
                   CASE WHEN x>=8 THEN 0.05 ELSE 0.00 END::DECIMAL(24,10) AS momentum_20, seq
            FROM sessions CROSS JOIN range(10) t(x);
            INSERT INTO panel SELECT trade_date, '0.BJ', 99, 0.9, seq FROM sessions
        """)
        yield con


def test_formation_before_return_measurement_no_survivor_refill_and_no_future_leak(history):
    base = dual.relative_style(history, DAY)
    assert base["formed"] == date(2025, 1, 1) and base["universe"] == 10
    assert base["spread"] == D("0.05") and not base["switch"]
    history.execute("UPDATE panel SET momentum_20=-1, liquidity_20=0 WHERE seq>20")
    history.execute("UPDATE panel SET liquidity_20=-liquidity_20 WHERE seq=20")
    assert dual.relative_style(history, DAY) == base
    history.execute("DELETE FROM panel WHERE symbol='0.SH' AND seq=20")
    history.execute("UPDATE panel SET momentum_20=0.0500000001 WHERE seq=20 AND symbol='9.SH'")
    result = dual.relative_style(history, DAY)
    assert result["switch"] and result["spread"] == D("0.05000000005")
    assert result["low"]["members_sha256"] == base["low"]["members_sha256"]
    assert result["low"]["observed"] == result["low"]["missing"] == 1
    history.execute("UPDATE panel SET momentum_20=NULL WHERE seq=20 AND symbol='1.SH'")
    with pytest.raises(ValueError, match="no continuous"):
        dual.relative_style(history, DAY)
    with pytest.raises(ValueError, match="formation"):
        dual.relative_style(history, DAY - timedelta(days=1))


def test_short_selection_never_reads_unmatured_cross_sections():
    days = [DAY + timedelta(days=i) for i in range(120)]
    names = ["volatility_20", "volume_stability_20", "liquidity_20"]
    specs = [FactorScoreSpec(k, VERSION) for k in names]
    policy = dual.ref.build_training_selection_policy("training_ic_v2", ic_horizon=20)
    evidence = {k: {d: D("0.1") for d in days[:100]} for k in names}
    expected = dual.fit_short(specs, evidence, days, policy)
    for k in names:
        evidence[k].update({d: D("-0.8") for d in days[100:]})
    assert dual.fit_short(specs, evidence, days, policy) == expected
    assert expected[1]["last_start"] == days[99]
    assert expected[1]["counts"] == dict.fromkeys(names, 100)
    with pytest.raises(ValueError, match="no mature"):
        dual.fit_short(specs, {k: {days[100]: D(1)} for k in names}, days, policy)
