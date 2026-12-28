from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import duckdb
import pytest

from app.strategies import MultiFactorStrategy
from scripts.research import compare_stock_rejection_factors as study

DAYS = [date(2024, 1, 1) + timedelta(days=i) for i in range(42)]


@pytest.fixture
def panel():
    with duckdb.connect() as db:
        # Missing the omitted column must still make D ineligible.
        db.execute("""
            CREATE TABLE panel AS SELECT symbol, d AS trade_date,
                liquidity_20, volatility_20, volume_stability_20
            FROM (VALUES ('A', 9.0, 3.0, 1.0), ('B', 2, 1, 3), ('C', 7, 2, 2), ('D', NULL, 0, 4))
                AS x(symbol, liquidity_20, volatility_20, volume_stability_20)
            CROSS JOIN (SELECT unnest(?) AS d)
        """, [DAYS])
        yield db


def test_zero_weight_keeps_coverage_and_only_reorders_on_rejection(panel):
    strategy = MultiFactorStrategy(top_n=1, allowed_security_types={"stock"})
    ranked = study.rejection_rankings(panel, DAYS[0], strategy)
    assert set(ranked) == {"plain", *study.DROPS}
    assert all(set(r.ranked) == {"A", "B", "C"} for r in ranked.values())
    assert ranked["omit_liquidity_20"].ranked[0] == "B"
    assert ranked["omit_volatility_20"].ranked[0] == "A"
    config = {"top_n": 1}
    windows = [
        NS(config=config, dates=[DAYS[0]], specs=study.ref.BALANCED),
        NS(config=config, dates=[DAYS[20]], specs=[study.ref.BALANCED[0]]),
    ]
    decisions = [{"gate": "fallback_reduced30"}, {"gate": "pass"}]
    paths, scores = study.factor_paths(panel, windows, decisions)
    assert list(scores) == [DAYS[0]]
    for path in paths.values():
        assert path.signals[0].target_weight == D("0.3")
        assert path.signals[-1].target_weight == 1
        assert path.previous == {"A"}
    assert [s.symbol for s in paths["plain"].signals] == ["B", "B", "A"]
    assert paths["plain"].signals[1].target_weight == 0
    assert [s.symbol for s in paths["omit_volatility_20"].signals] == ["A", "A"]


def test_no_fallback_from_error_or_unbound_comparator(panel):
    window = NS(config={"top_n": 1}, dates=[DAYS[1]], specs=study.ref.BALANCED[:1])
    with pytest.raises(ValueError, match="unexpected training"):
        study.factor_paths(panel, [window], [{"gate": "error"}])
    with pytest.raises(ValueError, match="fixed comparator"):
        study.factor_paths(panel, [window], [{"gate": "fallback_reduced30"}])


def test_post_hoc_labels_require_same_segment_and_do_not_extend_the_last_window():
    scores = {
        d: {k: {"A": D(1), "B": D(2), "C": D(3)} for k in ("plain", *study.DROPS)}
        for d in (DAYS[0], DAYS[-1])
    }
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE panel AS SELECT symbol, seq, d AS trade_date,
                CASE WHEN seq=1 THEN 10.00 ELSE last_close END AS close
            FROM (VALUES ('A', 9.00), ('B', 12.00), ('C', 1.00)) AS t(symbol, last_close)
            CROSS JOIN (VALUES (1, ?), (21, ?)) AS dates(seq, d);
        """, [DAYS[0], DAYS[20]])
        db.execute("""
            CREATE TABLE label_bars AS
            SELECT symbol, trade_date, seq, (symbol='C' AND seq=21)::INT AS segment FROM panel
        """)
        report = study.score_diagnostics(db, scores, DAYS)
        tail = study.score_diagnostics(db, {DAYS[-1]: scores[DAYS[-1]]}, DAYS)
        assert tail["comparable"] == 0
        assert set(tail["mean_ic"].values()) == {None}
    assert report["comparable"] == 1
    assert report["days"][0]["eligible"] == 3 and report["days"][0]["observed"] == 2
    assert report["days"][-1]["end"] is None
    assert report["mean_ic"]["plain"] == 1


def test_block_differences_are_paired_reproducible_and_keep_initial_pnl():
    same = [D(100)] * 65
    higher = [D(110)] * 65
    assert study.paired_blocks(same, same, D(100)) == {
        "relative_wealth": 0, "low": 0, "high": 0, "without_best_three": 0,
    }
    row = study.paired_blocks(same, higher, D(100))
    assert row == study.paired_blocks(same, higher, D(100))
    assert row["relative_wealth"] == D("0.1")
    assert row["without_best_three"] == 0
    assert row["low"] <= 0 < row["high"]
    with pytest.raises(ValueError, match="invalid paired"):
        study.paired_blocks(same[:40], same[:40], D(100))
    with pytest.raises(ValueError, match="invalid paired"):
        study.paired_blocks([D(0), *same[1:]], same, D(100))


def test_blocked_or_misaligned_results_are_never_compared():
    assert study.comparison({"blocked": "no fills"}, {}, D(1)) == {"blocked": ["no fills", None]}
    left = {"periods": [{"start": DAYS[0], "end": DAYS[1]}]}
    right = {"periods": [{"start": DAYS[1], "end": DAYS[2]}]}
    with pytest.raises(ValueError, match="unpaired"):
        study.comparison(left, right, D(1))
