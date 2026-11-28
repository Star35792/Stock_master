import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

from scripts.research import challenge_conditional_fill_paths as challenge
from scripts.research.challenge_conditional_fill_paths import (
    INITIAL_CASH,
    Plan,
    Tape,
    replay,
)

FIRST = "601298.SH"
SECOND = "601998.SH"
REVIEW = date(2026, 9, 23)


def _tape(days: int, *, low: str = "9.50") -> Tape:
    calendar = tuple(REVIEW + timedelta(days=i) for i in range(1, days + 1))
    bars = {
        (symbol, day): SimpleNamespace(
            close=D("10.00"), open=D("10.00"), high=D("10.50"), low=D(low),
            limit_down=D("9.00"), limit_up=D("11.00"), is_suspended=False,
            special_treatment_status="normal", volume=D(100_000),
        )
        for symbol in (FIRST, SECOND) for day in (REVIEW, *calendar)
    }
    return Tape(REVIEW, calendar, bars)


def test_untouched_buy_expires_at_three_sessions_without_cash_or_shares() -> None:
    tape = _tape(4, low="9.91")
    results = list(replay(tape, (Plan(FIRST, D("9.90")),)))
    assert len(results) == 1
    state = results[0]
    assert state.cash == INITIAL_CASH
    assert not state.holdings and state.pending is None
    assert len(state.attempts) == 3
    assert state.attempts[-1].status == "not_reached_expired"


def test_partial_buy_releases_slot_and_only_debits_its_filled_shares() -> None:
    tape = _tape(2)
    plans = (Plan(FIRST, D("9.90")), Plan(SECOND, D("9.90")))
    state = next(s for s in replay(tape, plans) if s.attempts[0].fill_quantity == 200)
    buy = state.attempts[0]
    assert buy.order.shares == 500
    assert buy.status == "partial_buy_cancelled_remainder"
    assert buy.cash == INITIAL_CASH - buy.fill_quantity * D("9.90") - buy.fee
    assert buy.shares_after == ((FIRST, 200),)
    assert state.attempts[1].order.symbol == SECOND


def test_day_volume_only_caps_fill_and_never_changes_the_submitted_order() -> None:
    tape = _tape(3)
    plans = (Plan(FIRST, D("9.90")),)
    for day, volume in zip(tape.days, (D(0), None, D(150)), strict=True):
        tape.bars[FIRST, day].volume = volume
    paths = list(replay(tape, plans))
    assert {path.attempts[-1].fill_quantity for path in paths} == {0, 100}
    for path in paths:
        assert all(item.order.shares == 500 for item in path.attempts)
        assert [item.status for item in path.attempts[:2]] == [
            "insufficient_or_unknown_session_volume",
            "insufficient_or_unknown_session_volume",
        ]


def test_partial_sell_carries_residual_and_fresh_fees_to_next_session() -> None:
    tape = _tape(7)
    plans = (Plan(FIRST, D("9.90")),)
    state = next(s for s in replay(tape, plans) if len(s.attempts) == 3
                 and [a.fill_quantity for a in s.attempts] == [200, 100, 100])
    buy, partial, final = state.attempts
    assert partial.day == tape.days[5]
    assert partial.status == "partial_sell_remaining"
    assert final.order.shares == 100 and final.day == tape.days[6]
    assert not state.holdings and state.pending is None
    assert state.cash == buy.cash + D(2000) - partial.fee - final.fee
    assert state.drawdown <= state.drawdown_ceiling
    ledger = challenge._markdown_ledger(tape, state)
    assert "部分买入，余量取消" in ledger[3]
    assert "无活动委托" in ledger[4]
    assert f"{FIRST} 200 × 10.00" in ledger[4]
    assert "部分卖出，余量留待下一开盘" in ledger[-2]
    assert f"{FIRST} 100 × 10.00" in ledger[-2]
    assert f"空仓 | {state.equity:.2f}" in ledger[-1]


def test_truncating_future_bars_preserves_all_possible_prefixes() -> None:
    tape = _tape(7)
    plans = (Plan(FIRST, D("9.90")), Plan(SECOND, D("9.90")))
    cutoff = tape.days[3]
    early = replace(tape, days=tape.days[:4],
                    bars={key: row for key, row in tape.bars.items() if key[1] <= cutoff})
    assert {state.attempts for state in replay(early, plans)} == {
        tuple(a for a in state.attempts if a.day <= cutoff) for state in replay(tape, plans)
    }


def test_refusal_budget_shrinks_before_submission_and_blocks_second_order() -> None:
    tape = _tape(2)
    plans = (Plan(FIRST, D("9.90")), Plan(SECOND, D("9.90")))
    state = next(s for s in replay(tape, plans, refusals=30) if s.attempts[0].fill_quantity)
    assert state.attempts[0].order.shares == 100
    assert len(state.attempts) == 1
    assert state.maximum_positions == 1


def test_strict_replay_emits_only_evidence_when_a_session_is_missing(monkeypatch, capsys):
    tape = _tape(2)
    monkeypatch.setattr(challenge, "CASES", {REVIEW: ((FIRST, "9.90", "10.00", "9.90"),)})
    monkeypatch.setattr(challenge, "read_tape", lambda *args: tape)
    monkeypatch.setattr(challenge.settings, "metadata_db_path", ":memory:")
    monkeypatch.setattr(
        challenge.duckdb, "connect",
        lambda path, *, read_only: nullcontext(object()),
    )
    monkeypatch.setattr(
        challenge.WarmResearchReadRepository,
        "reported_execution_keys",
        lambda *args, **kwargs: {(FIRST, tape.days[0])},
    )
    challenge.main(["--require-reported-evidence"])
    assert json.loads(capsys.readouterr().out) == {
        REVIEW.isoformat(): {
            "status": "blocked_reported_evidence",
            "execution_evidence": {
                "status": "incomplete",
                "expected": 2,
                "matched": 1,
                "first_missing": [FIRST, tape.days[1].isoformat()],
            },
        },
    }
    challenge.main(["--require-reported-evidence", "--ledger", str(REVIEW), "technical", "1"])
    blocked = capsys.readouterr().out
    assert f"证据不足，未运行 | 1/2 | {FIRST} {tape.days[1]}" in blocked
    assert "收盘现金" not in blocked

    challenge.main(["--ledger", str(REVIEW), "technical", "1"])
    scenario = capsys.readouterr().out
    assert f"| 1 | {FIRST} | 9.90 |" in scenario
    assert "历史模拟情景" in scenario
    assert "触价但本路径零成交 | 100000.00 | 空仓 | 100000.00" in scenario
