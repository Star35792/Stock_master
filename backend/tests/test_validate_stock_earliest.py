from datetime import date, timedelta

import duckdb
import pytest

from scripts.research import validate_stock_earliest as study

DAYS = [date(2016, 10, 28) + timedelta(days=i) for i in range(320)]


def test_missing_history_is_visible_but_a_missing_training_or_test_day_blocks():
    with duckdb.connect() as con:
        factors = ", ".join(
            f"CASE WHEN d>=DATE '2016-11-10' THEN 0.01 END AS {name}"
            for name in study.KNOWN_FACTORS
        )
        con.execute(f"""
            CREATE TABLE panel AS SELECT d AS trade_date, {factors}
            FROM (SELECT unnest(?) AS d)
        """, [[DAYS[0]-timedelta(days=1), *DAYS]])
        info = study.warmup(con, DAYS)
        assert info["partial_prehistory"] is True and info["earlier_sections"] == 1
        assert set(info["first_valid"].values()) == {date(2016, 11, 10)}
        con.execute("BEGIN")
        con.execute("UPDATE panel SET ret_1d=NULL")
        with pytest.raises(ValueError, match="factor unavailable"):
            study.warmup(con, DAYS)
        con.execute("ROLLBACK")
        for day in (DAYS[0], DAYS[128], DAYS[-1]):
            con.execute("BEGIN")
            con.execute("DELETE FROM panel WHERE trade_date=?", [day])
            with pytest.raises(ValueError, match="cross-section"):
                study.warmup(con, DAYS)
            con.execute("ROLLBACK")


def test_counts_accept_only_mature_evidence_for_both_trainings():
    train = dict(
        train=[DAYS[0], DAYS[259]], test=[DAYS[260], DAYS[319]],
        primary=dict(gate="exit", observations=dict.fromkeys(study.KNOWN_FACTORS, 200)),
        secondary=dict(
            gate="pass", train=[DAYS[140], DAYS[259]],
            counts=dict.fromkeys(study.KNOWN_FACTORS, 100),
        ),
        decisions=[],
    )
    result = study.training_counts(DAYS, [train])
    assert result[0]["primary_gate"] == "exit"
    with pytest.raises(ValueError, match="schedule"):
        study.training_counts(DAYS, [{**train, "test": [DAYS[261], DAYS[319]]}])
    for part, key, invalid in (
        ("primary", "observations", 260), ("secondary", "counts", 101),
        ("primary", "observations", 0),
    ):
        broken = {**train[part][key], "ret_1d": invalid}
        with pytest.raises(ValueError, match="evidence"):
            study.training_counts(DAYS, [{**train, part: {**train[part], key: broken}}])


def test_earliest_never_silently_moves_to_another_period():
    assert study.ACCOUNTS == ("baseline", "long", "split", "style", "style75")
    assert "earliest" not in study.study.PERIODS
    with pytest.raises(ValueError, match="600-session"):
        study.compare(None, None, study.ref.PERIODS["early"])
