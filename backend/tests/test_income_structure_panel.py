"""No production data. The original demand fixture provides in-memory snapshot views."""

import json
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.factors import price_volume_structure as model
from scripts.research import income_structure_panel as rule
from tests.test_income_demand import DAYS, SYMBOLS, _menu, snapshot as snapshot

A, B, C, E = SYMBOLS[:4]
DATES = DAYS[25:]


@pytest.fixture
def panel(snapshot, monkeypatch):
    snapshot.append("""
        CREATE TABLE market.corporate_action (
            symbol VARCHAR, ex_date DATE, id INT, action_type VARCHAR
        )
    """)
    monkeypatch.setattr(rule, "SAMPLE", len(DATES))
    menus = {d: Row(day=d, close=_menu(0).close) for d in DATES}
    menus[DATES[0]].close = _menu(1).close
    return menus, snapshot


def _prepare(menus):
    return rule.prepare(Row(days=DAYS), menus)


def test_first_close_has_a_full_window_and_past_appearances_remain_observed(panel, monkeypatch):
    menus, edits = panel
    menus[DATES[-1]].close = _menu(2).close
    original = model.measure
    calls = []

    def measured(bars, *, sessions, trade_date):
        assert len(sessions) == len(bars) == 26 and sessions[-1] == trade_date
        assert [x.trade_date for x in bars] == sessions
        calls.append((trade_date, bars[0].symbol))
        return original(bars, sessions=sessions, trade_date=trade_date)

    monkeypatch.setattr(model, "measure", measured)
    daily, proof = _prepare(menus)
    first = daily[DATES[0]]
    assert list(first.rows) == [A] and first.start == DAYS[0]
    assert len(calls) == len(DATES) + 1 and calls[-1] == (DATES[-1], B)
    assert proof["tracked"]["evaluated"] == len(calls)
    assert proof["candidates"]["evaluated"] == 3
    assert proof["symbols"] == 2
    rule.verify(daily, json.loads(json.dumps(proof, sort_keys=True)), menus)
    with pytest.raises(TypeError):
        daily[first.day] = None
    with pytest.raises(TypeError):
        first.rows[A] = None
    with pytest.raises(TypeError):
        first.gaps[A] = "missing_bar"
    # Later membership cannot open the symbol early, including its warm-up input hashes.
    menus[DATES[-1]].close = _menu(3).close
    edits.append("UPDATE market.daily_bar SET close=9.80 WHERE trade_date='2025-03-02'")
    revised, second = _prepare(menus)
    assert all(revised[d] == daily[d] for d in DATES[:-1])
    assert C in revised[DATES[-1]].rows and proof["signal_sha256"] != second["signal_sha256"]
    assert revised[DATES[-1]].rows[A] != daily[DATES[-1]].rows[A]


def test_original_model_observes_quiet_retest_breakout_and_stall(panel):
    menus, edits = panel
    menus[DATES[0]].close = _menu(3).close
    edits.append("""
        ALTER TABLE market.daily_bar ALTER COLUMN low TYPE DECIMAL(5,2);
        UPDATE market.daily_bar SET high=10.10,low=9.9,close=10,volume=100,amount=1000;
        UPDATE market.daily_bar SET high=10.60,close=10.40
            WHERE symbol='600001.SH' AND trade_date='2025-01-25';
        UPDATE market.daily_bar SET high=10.50,low=10.10,open=10.2,close=10.20,volume=70,amount=714
            WHERE symbol='600001.SH' AND trade_date='2025-01-26';
        UPDATE market.daily_bar SET high=10.50,close=10.40,volume=120,amount=1200
            WHERE symbol='600002.SH' AND trade_date='2025-01-26';
        UPDATE market.daily_bar SET volume=150,amount=1500
            WHERE symbol='600003.SH' AND trade_date='2025-01-26';
    """)
    daily, proof = _prepare(menus)
    row = daily[DATES[0]].rows
    bars = [model.Bar(A, d, D("10.1"), D("9.9"), D(10), D(100)) for d in DAYS[:26]]
    bars[-2] = replace(bars[-2], high=D("10.60"), close=D("10.40"))
    bars[-1] = replace(bars[-1], high=D("10.50"), low=D("10.10"), close=D("10.20"), volume=D(70))
    assert row[A] == model.measure(bars, sessions=DAYS, trade_date=DATES[0])
    assert row[A].breakout_retest_5 and row[A].quiet_pullback
    assert row[B].volume_breakout_20 and row[C].high_volume_stall
    counts = proof["candidates"]["signals"]
    assert counts["positive_fit"] == 2
    assert (
        counts["pullback_and_retest"]
        == counts["volume_breakout_20"]
        == counts["high_volume_stall"]
        == 1
    )


@pytest.mark.parametrize("kind", ["cash_dividend", "rights_issue", "unknown"])
def test_every_ex_date_including_window_anchor_invalidates_exactly_26_windows(panel, kind):
    menus, edits = panel
    edits.append(f"INSERT INTO market.corporate_action VALUES ('{A}', '2025-01-26', 4, '{kind}')")
    daily, proof = _prepare(menus)
    assert all(daily[d].rows[A] is None for d in DATES[:26])
    assert daily[DATES[25]].start == DATES[0] and daily[DATES[26]].rows[A] is not None
    assert proof["tracked"]["reasons"] == {"corporate_action": 26}
    assert proof["candidates"]["reasons"] == {"corporate_action": 1}


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("UPDATE market.daily_bar SET is_suspect=true", "untrusted_bar"),
        ("UPDATE market.daily_bar SET is_suspended=true", "untrusted_bar"),
        ("UPDATE market.daily_bar SET amount=NULL", "infeasible_trades"),
        ("UPDATE market.daily_bar SET volume=0.01", "infeasible_trades"),
        ("UPDATE market.daily_bar SET open=8", "infeasible_trades"),
        ("UPDATE market.daily_bar SET amount=1", "infeasible_trades"),
        ("DELETE FROM control.market.security_status_event", "missing_status"),
        ("UPDATE control.market.security_status_event SET status='star_st'", "blocked_status"),
        ("UPDATE control.market.security_status_event SET status='st'", "blocked_status"),
        ("UPDATE market.daily_bar SET adjust_type='other'", "missing_bar"),
    ],
)
def test_first_price_also_requires_turnover_and_trusted_normal_status(panel, sql, reason):
    menus, edits = panel
    edits.append(sql + " WHERE trade_date='2025-01-01'")
    daily, proof = _prepare(menus)
    assert daily[DATES[0]].rows[A] is None and daily[DATES[1]].rows[A] is not None
    assert proof["tracked"]["reasons"] == proof["candidates"]["reasons"] == {reason: 1}


def test_original_missing_bar_and_earliest_obstruction_in_each_window(panel):
    menus, edits = panel
    menus[DATES[0]].close = _menu(4).close
    edits.append(f"INSERT INTO market.corporate_action VALUES ('{E}', '2025-01-20', 42, 'split')")
    daily, proof = _prepare(menus)
    assert daily[DATES[14]].gaps[E] == "missing_bar"
    assert daily[DATES[15]].gaps[E] == "corporate_action"
    assert E not in daily[DATES[20]].gaps
    assert proof["tracked"]["reasons"] == dict(missing_bar=15, corporate_action=5)
    assert proof["candidates"]["missing"] == 1


def test_raw_amount_is_bound_even_if_no_signal_changes(panel):
    menus, edits = panel
    first, proof = _prepare(menus)
    edits.append("UPDATE market.daily_bar SET amount=amount+1 WHERE trade_date='2025-01-01'")
    other, revised = _prepare(menus)
    assert proof["input_sha256"] != revised["input_sha256"]
    assert proof["signal_sha256"] == revised["signal_sha256"]
    assert first[DATES[0]].rows == other[DATES[0]].rows
    with pytest.raises(ValueError, match="receipt"):
        rule.verify(other, proof, menus)


def test_invalid_proof_or_changed_scope_fails_closed(panel):
    menus, _ = panel
    menus[DATES[0]].close = _menu(2).close
    daily, proof = _prepare(menus)
    menus[DATES[0]].close["income"] = tuple(reversed(menus[DATES[0]].close["income"]))
    with pytest.raises(ValueError, match="receipt"):
        rule.verify(daily, proof, menus)
    del proof["proof_sha256"]
    proof["candidates"]["signals"]["quiet_pullback"] = 999
    with pytest.raises(ValueError, match="coverage"):
        rule.validate_proof(dict(proof, proof_sha256=rule.digest(proof)))
    menus[DATES[0]].close = _menu(0).close
    empty, receipt = _prepare(menus)
    assert receipt["symbols"] == 0 and not any(item.rows for item in empty.values())


def test_bad_listing_and_duplicate_names_cannot_create_coverage(panel):
    menus, edits = panel
    menus[DATES[0]].close["income"] *= 2
    with pytest.raises(ValueError, match="shortlist"):
        _prepare(menus)
    menus[DATES[0]].close = _menu(5).close
    daily, proof = _prepare(menus)
    outside = SYMBOLS[4]
    assert daily[DATES[0]].gaps[outside] == "outside_listing"
    assert proof["tracked"]["reasons"]["outside_listing"] == len(DATES)
    edits.append("UPDATE control.market.security SET currency='other'")
    with pytest.raises(ValueError, match="catalog"):
        _prepare(menus)


def test_wrong_signal_or_gap_cannot_be_reused_with_a_valid_receipt(panel):
    menus, _ = panel
    daily, proof = _prepare(menus)
    d = DATES[0]
    row = daily[d]
    for altered in (
        row._replace(rows={A: replace(row.rows[A], trend_deviation_20=D("0.121212"))}),
        row._replace(rows={A: None}),
        row._replace(gaps={A: "missing_bar"}),
        row._replace(rows={A: row.rows[A], B: row.rows[A]}),
    ):
        with pytest.raises(ValueError):
            rule.verify({**daily, d: altered}, proof, menus)


@pytest.mark.parametrize(
    "edit",
    [
        "UPDATE market.daily_bar SET selected_raw_id=1",
        "INSERT INTO market.daily_bar SELECT * FROM market.daily_bar WHERE trade_date='2025-01-01'",
        "DELETE FROM control.market.trading_calendar "
        "WHERE trade_date='2025-01-01' AND exchange='SZ'",
    ],
)
def test_misaligned_or_ambiguous_observations_are_fatal(panel, edit):
    menus, edits = panel
    with pytest.raises(ValueError, match="prehistory"):
        rule.prepare(Row(days=DAYS[1:]), menus)
    edits.append(edit)
    with pytest.raises(ValueError, match="identity|misaligned|calendar"):
        _prepare(menus)


def test_no_implicit_reader():
    with pytest.raises(ValueError, match="snapshot"):
        rule.prepare(None, None)
