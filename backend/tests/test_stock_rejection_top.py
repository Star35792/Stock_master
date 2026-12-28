from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from app.backtest import TargetWeightSignal
from scripts.research import audit_stock_rejection_top as study

DAYS = [date(2025, 1, 1) + timedelta(days=i) for i in range(22)]
COMMON = {str(i) for i in range(19)}
LEFT, RIGHT = COMMON | {"a"}, COMMON | {"b"}


def test_top_contrast_full_coverage_and_cancellation_without_reweighting():
    values = dict.fromkeys(COMMON, D(0)) | dict(a=D("0.1"), b=D("0.3"), extra=D("-0.4"))
    pair = study.contrast(LEFT, RIGHT, values, {})
    assert pair["complete_delta"] == pair["exclusive_delta"] == D("0.01")
    assert pair["plain_excess"] == D("0.005") and pair["omit_excess"] == D("0.015")
    assert pair["pool_mean"] == 0
    del values["1"]
    gap = study.contrast(LEFT, RIGHT, values, {"1": "suspended"})
    assert gap["exclusive_delta"] == D("0.01") and gap["complete_delta"] is None
    assert gap["missing"]["common"] == {"suspended": 1} and "plain" not in gap
    tie = study.contrast(LEFT, LEFT, values, {"1": "suspended"})
    assert tie["exclusive_delta"] == 0 and tie["complete_delta"] is None


@pytest.mark.parametrize(("absent", "offset"), [("a", "-0.3"), ("b", "0.1")])
def test_unknown_break_even_sum_has_the_right_sign_and_no_imputation(absent, offset):
    values = dict.fromkeys(COMMON, D(0)) | dict(a=D("0.1"), b=D("0.3"))
    del values[absent]
    pair = study.contrast(LEFT, RIGHT, values, {absent: "other_gap"})
    assert pair["offsetting_unknown_sum"] == D(offset)
    assert pair["known_contribution"] == -D(offset)/20
    assert pair["exclusive_delta"] is pair["complete_delta"] is None
    for left, issues in ((LEFT, {}), (COMMON, {absent: "other_gap"}), (LEFT, {"1": "other"})):
        with pytest.raises(ValueError, match="coverage"):
            study.contrast(left, RIGHT, values, issues)


def test_open_horizon_gap_reasons_and_state_conflicts():
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE sessions AS SELECT unnest(?) trade_date, unnest(?) seq
        """, [DAYS, list(range(22))])
        con.execute("""
            CREATE TABLE label_bars AS
            SELECT symbol,trade_date,seq, (seq>10 AND symbol IN ('C','D','E','F'))::INT segment,
                   CAST(CASE seq WHEN 1 THEN 10 WHEN 21 THEN 11 ELSE 50 END
                        AS DECIMAL(20,8)) adjusted_open
            FROM sessions CROSS JOIN (SELECT unnest(['A','B','C','D','E','F']) symbol)
            WHERE NOT (seq=10 AND symbol IN ('C','D','E','F'))
        """)
        con.execute("CREATE TABLE invalid_events AS SELECT 'D' AS symbol, ? AS ex_date", [DAYS[10]])
        flags = {
            DAYS[10]: {"B": ["delisted"], "C": ["suspended"], "F": ["normal", "suspended"]},
        }
        values, missing = study.label_returns(con, DAYS, set("ABCDEF"), flags)
        assert values == {"A": D("0.1")}
        assert missing == {
            "B": "state_conflict", "C": "suspended", "D": "invalid_action",
            "E": "other_gap", "F": "state_conflict",
        }
        con.execute("UPDATE label_bars SET adjusted_open=0 WHERE symbol='A' AND seq=1")
        with pytest.raises(ValueError, match="adjusted open"):
            study.label_returns(con, DAYS, {"A"}, {})
        with pytest.raises(ValueError, match="forward calendar"):
            study.label_returns(con, DAYS[:-1], {"A"}, {})
        with pytest.raises(ValueError, match="signal-day"):
            study.label_returns(con, DAYS, {"G"}, {})


def test_status_query_retains_conflicts_but_not_unrelated_records():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security_status_event(
                symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR, batch_id INT
            );
            INSERT INTO control.market.security_status_event VALUES
            ('A','2025-01-02','normal','a',1), ('A','2025-01-02','suspended','b',2),
            ('A','2025-01-03','normal','a',3), ('B','2025-01-02','normal','a',1),
            ('A','2025-02-01','delisted','c',4);
        """)
        assert [r[2] for r in study.states(con, DAYS)] == ["normal", "suspended"]


def test_frozen_weights_and_targets_before_availability_and_unmatured_day():
    day = DAYS[0]
    scores = {day: {k: {s: D(1) for s in LEFT} for k in study.NAMES}}
    paths = {
        k: Row(signals=[TargetWeightSignal(day, s, D("0.015")) for s in sorted(LEFT)])
        for k in study.NAMES
    }
    windows = [Row(days=DAYS, dates=[day])]
    info = [dict(gate="fallback_reduced30")]
    archive = dict(
        targets_sha256={k: study.replay.digest(p.signals) for k, p in paths.items()},
        score_diagnostics=dict(days=[dict(day=str(day), eligible=20)]),
    )
    args = (scores, paths, windows, info, archive)
    frozen = study.freeze_targets(*args)
    row, = study.diagnose(None, frozen, DAYS[:-1], {})
    assert row["end"] is None and "complete_delta" not in row and row["overlap"] == 20
    paths["plain"].signals[0] = TargetWeightSignal(day, "0", D("0.014"))
    with pytest.raises(ValueError, match="targets"):
        study.freeze_targets(*args)
    archive["targets_sha256"]["plain"] = study.replay.digest(paths["plain"].signals)
    with pytest.raises(ValueError, match="weights"):
        study.freeze_targets(*args)
    with pytest.raises(ValueError, match="archived"):
        study.run(b"{}")


def test_blocks_preserve_ids_and_missing_dates_in_each_period():
    a = [
        dict(block=i//3, delta=D(x) if x is not None else None)
        for i, x in enumerate([1, 1, 1, 0, None, -3, None, None, None])
    ]
    b = [dict(block=0, delta=D(7))]
    first = study.paired_dates([a, b], "delta")
    assert first == study.paired_dates([a, b], "delta")
    assert first["days"] == 6 and first["blocks"] == 4 and first["usable_blocks"] == 3
    assert first["wins"] == 4 and first["ties"] == 1
    assert first["average"] == D(7)/6 and first["without_best_three"] == -D(2)/3
    assert first["draws"] == 2000 and first["empty"] == 0
    assert study.paired_dates([a], "delta")["empty"] > 0
    tiny = study.paired_dates([b], "delta")
    assert tiny["without_best_three"] is tiny["low"] is tiny["high"] is None
    with pytest.raises(ValueError, match="duplicated"):
        study.summarize([[dict(day=DAYS[0]), dict(day=DAYS[0])]])
