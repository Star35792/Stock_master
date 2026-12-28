from datetime import date, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from scripts.research import challenge_stock_label_continuity as labels

DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(141)]


@pytest.fixture
def example():
    # Five securities. One interior break, one missing t+20 and one missing only t+21.
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE label_bars AS
            WITH rows AS (
                SELECT i::VARCHAR AS symbol, unnest(?) AS trade_date,
                    generate_subscripts(?, 1)-1 AS seq, i
                FROM range(1, 6) AS t(i)
            )
            SELECT symbol, trade_date, seq,
                seq-row_number() OVER (PARTITION BY symbol ORDER BY seq) AS segment,
                (1000 - i*seq)::DECIMAL AS adjusted_open
            FROM rows WHERE NOT (
                (i=3 AND seq=10) OR (i=4 AND seq=20) OR (i=5 AND seq=21)
            )
        """, [DAYS, DAYS])
        specs = ", ".join(f"symbol::DECIMAL AS {k}" for k in labels.KNOWN_FACTORS)
        db.execute(f"""
            CREATE TABLE panel AS
            SELECT trade_date, seq, symbol, (1000 + symbol::INT*seq)::DECIMAL AS close,
                   {specs} FROM label_bars
        """)
        yield db


def test_endpoint_break_no_exit_and_extra_session_are_distinct(example):
    result = labels.training_scope(example, DAYS[:120])
    assert result["starts"] == 497
    assert result["starts"] == result["missing_endpoint"] + result["endpoints"]
    assert result["endpoints"] == result["internal_break"] + result["continuous"]
    assert result["continuous"] == (
        result["matched"] + result["final_start_excluded"] + result["lost_next_session"]
    )
    rows = example.execute("""
        SELECT symbol,endpoint,contiguous,matched FROM training_scope WHERE seq=0 ORDER BY 1
    """).fetchall()
    assert rows == [
        ("1", True, True, True), ("2", True, True, True), ("3", True, False, False),
        ("4", False, False, False), ("5", True, True, False),
    ]
    # Future bars physically exist but no extra endpoint may use them.
    last = example.execute("SELECT bool_or(matched) FROM training_scope WHERE seq=99")
    assert not last.fetchone()[0]
    assert example.execute("SELECT count(*) FROM panel WHERE seq=0").fetchone()[0] == 5


def test_matched_close_and_open_use_same_rows_with_opposite_rankings(example):
    coverage = labels.training_scope(example, DAYS[:120])
    for arm, expected in (("continuous", 1), ("matched_close", 1), ("next_open", -1)):
        values = labels.alternative_ics(example, arm, coverage)
        assert len(values) == len(labels.KNOWN_FACTORS)
        for series in values.values():
            assert series[DAYS[0]] == expected
            assert max(series) == DAYS[119-labels.LAGS[arm]]
    with pytest.raises(ValueError, match="incomplete target cohort"):
        labels.alternative_ics(example, "next_open", {**coverage, "matched": 99})
    with pytest.raises(ValueError, match="unknown label"):
        labels.alternative_ics(example, "wrong", coverage)


def test_cannot_cross_signal_window_even_if_later_evidence_already_cached():
    evidence = {"f": {d: D(i) for i, d in enumerate(DAYS)}}
    for arm, lag in labels.LAGS.items():
        train = DAYS[10:130]
        data = labels.sliced_ics(arm, evidence, train)["f"]
        assert list(data) == train[:-lag]
        assert max(data) == DAYS[129-lag]
        assert len(data) == 120-lag
    with pytest.raises(ValueError, match="no mature"):
        labels.sliced_ics("next_open", {"f": {DAYS[99]: D(1)}}, DAYS[:120])
    with pytest.raises(ValueError, match="training window"):
        labels.sliced_ics("plain", evidence, DAYS[:119])


def test_inconsistent_segments_or_missing_entry_price_must_stop(example):
    example.execute("UPDATE label_bars SET adjusted_open=0 WHERE seq=1 AND symbol='1'")
    with pytest.raises(ValueError, match="inconsistent"):
        labels.training_scope(example, DAYS[:120])


def test_pair_ic_metrics_on_intersection_only():
    a, b, c = DAYS[:3]
    result = labels.compare_ics({"x": {a: D(1), b: D(0)}}, {"x": {b: D(-1), c: D(1)}})
    assert result == {"x": dict(
        paired_days=1, base_only=1, candidate_only=1, mean_delta=-1, mean_absolute_delta=1,
    )}
