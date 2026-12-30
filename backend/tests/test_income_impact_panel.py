"""Exercise frozen-view input checks using only synthetic, in-memory DuckDB tables."""

import json
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.strategies.income_impact import Gap
from scripts.research import income_impact as rule
from tests.test_income_demand import DAYS, SYMBOLS, _menu, snapshot as snapshot

S = SYMBOLS[0]
DATES = [*DAYS, DAYS[-1] + timedelta(days=1), DAYS[-1] + timedelta(days=2)]
SETUP = """
    INSERT INTO control.market.trading_calendar
        SELECT exchange,trade_date+2,is_open FROM control.market.trading_calendar
        WHERE trade_date>=DATE '2025-03-01';
    INSERT INTO market.daily_bar
        SELECT * REPLACE (trade_date+2 AS trade_date, selected_raw_id+1000 AS selected_raw_id)
        FROM market.daily_bar WHERE trade_date>=DATE '2025-03-01';
    INSERT INTO control.market.security_status_event
        SELECT * REPLACE (trade_date+2 AS trade_date) FROM control.market.security_status_event
        WHERE trade_date>=DATE '2025-03-01';
    UPDATE market.daily_bar SET close=0.01 * (
        1000 - (trade_date - DATE '2025-01-02') // 2 - 2*((trade_date - DATE '2025-01-02') % 2)
    ) WHERE symbol='600001.SH' AND trade_date>=DATE '2025-01-02';
    CREATE TABLE market.corporate_action (
        symbol VARCHAR, ex_date DATE, id INT, action_type VARCHAR, cash_dividend DECIMAL(14,8),
        source_name VARCHAR, bonus_share_ratio DECIMAL, transfer_share_ratio DECIMAL,
        rights_issue_ratio DECIMAL, rights_issue_price DECIMAL, split_ratio DECIMAL,
        record_date DATE, payment_date DATE
    );
"""
CASH = """
    INSERT INTO market.corporate_action VALUES
        ('600001.SH',DATE '2025-01-12',31,'cash_dividend',0.01234567,'fixture',
         NULL,NULL,NULL,NULL,NULL,NULL,NULL)
"""


@pytest.fixture
def panel(snapshot, monkeypatch):
    snapshot.append(SETUP)
    monkeypatch.setattr(rule, "SAMPLE", len(DATES))
    # A single signal at the start, with no subsequent shortlist membership.
    menus = {d: Row(day=d, close={"income": ()}) for d in DATES}
    menus[DATES[0]].close = _menu(1).close
    return menus, snapshot


def _prepare(menus):
    return rule.prepare(Row(days=DATES), menus)


def test_first_possible_holding_through_last_close_and_reproducible_proof(panel):
    menus, edits = panel
    edits.append(CASH)
    daily, proof = _prepare(menus)
    assert not daily[DATES[0]].rows and daily[DATES[1]].rows[S].review == Gap.WARMUP
    assert daily[DATES[11]].rows[S].quote.cash_per_share == D(".01234567")
    assert daily[DATES[61]].start == DATES[1]
    assert proof["observations"] == 62 and proof["gaps"] == {"warmup": 60}
    assert proof["evaluated"] == proof["negative"] == proof["both"] == 2
    rule.verify(daily, proof, menus)
    rule.validate_proof(json.loads(json.dumps(proof)))
    with pytest.raises(TypeError):
        daily[DATES[-1]].rows[S] = None
    with pytest.raises(TypeError):
        daily[DATES[-1]] = None
    edits.append("UPDATE market.daily_bar SET close=9.80 WHERE trade_date=DATE '2025-03-04'")
    later, second = _prepare(menus)
    assert all(daily[d] == later[d] for d in DATES[:-1])
    assert proof["input_sha256"] != second["input_sha256"]
    with pytest.raises(ValueError, match="receipt"):
        rule.verify(later, proof, menus)
    menus[DATES[-1]].impact = later[DATES[-1]]
    with pytest.raises(ValueError, match="misaligned"):
        rule.verify(daily, proof, menus)


@pytest.mark.parametrize(
    "edit,reason",
    [
        ("UPDATE market.daily_bar SET is_suspended=true", "untrusted_bar"),
        ("UPDATE market.daily_bar SET is_suspect=true", "untrusted_bar"),
        ("UPDATE market.daily_bar SET amount=NULL", "infeasible_trades"),
        ("UPDATE market.daily_bar SET volume=NULL", "infeasible_trades"),
        ("UPDATE control.market.security_status_event SET status='st'", "blocked_status"),
        ("UPDATE control.market.security_status_event SET status='star_st'", "blocked_status"),
        ("DELETE FROM market.daily_bar", "missing_bar"),
    ],
)
def test_invalid_session_cannot_be_skipped_in_either_arm(panel, edit, reason):
    menus, edits = panel
    edits.append(edit + " WHERE trade_date=DATE '2025-02-01'")
    daily, proof = _prepare(menus)
    assert proof["reasons"] == {reason: 1} and proof["evaluated"] == 0
    assert all(daily[d].rows[S].review == Gap.MISSING for d in DATES[-2:])
    rule.validate_proof(proof)


@pytest.mark.parametrize(
    "edit",
    [
        CASH,
        "UPDATE market.corporate_action SET id=NULL",
        "UPDATE market.corporate_action SET bonus_share_ratio=.20",
        "UPDATE market.corporate_action SET action_type='unsupported'",
        "UPDATE market.corporate_action SET payment_date=ex_date+1",
        "UPDATE market.corporate_action SET cash_dividend=NULL",
    ],
)
def test_unknown_or_overlapping_action_is_not_a_zero_dividend(panel, edit):
    menus, edits = panel
    edits.extend((CASH, edit))
    daily, proof = _prepare(menus)
    assert proof["reasons"] == {"unsupported_action": 1} and proof["evaluated"] == 0
    assert daily[DATES[-1]].rows[S].review == Gap.MISSING


def test_missing_amount_on_the_initial_close_only_does_not_require_a_61st_amount(panel):
    menus, edits = panel
    edits.append("UPDATE market.daily_bar SET amount=NULL WHERE trade_date=DATE '2025-01-02'")
    daily, proof = _prepare(menus)
    assert daily[DATES[1]].rows[S].quote.amount_fen is None
    assert proof["evaluated"] == 2


def test_evidence_and_calendar_are_checked_offline(panel):
    menus, edits = panel
    daily, proof = _prepare(menus)
    for update in (
        dict(impact=4),
        dict(negative=0),
        dict(gaps={}),
        dict(sessions=1000),
        dict(input_sha256="x"),
        dict(automatic_promotion=0),
        dict(evaluated=True),
        dict(reasons={"unrecorded": 1}),
        dict(gaps={"warmup": 59, "missing": 1}),
    ):
        with pytest.raises(ValueError):
            rule.validate_proof({**proof, **update})
    with pytest.raises(ValueError, match="calendar"):
        rule.prepare(Row(days=DATES[:-1]), menus)
    with pytest.raises(ValueError, match="misaligned"):
        rule.verify(dict(list(daily.items())[1:]), proof, menus)
    edits.append("UPDATE market.daily_bar SET selected_raw_id=1")
    with pytest.raises(ValueError, match="source identity"):
        _prepare(menus)


def test_impact_never_falls_back_to_active_databases():
    with pytest.raises(ValueError, match="snapshot"):
        _prepare({})
