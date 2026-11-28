from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research.challenge_conditional_fill_paths import (
    Account,
    Holding,
    Plan,
    SecondBuyDecision,
    SecondBuySnapshot,
    Tape,
    _select_with_second_buy,
    replay,
    summarize,
)
from scripts.research.challenge_conditional_portfolio_drawdown import Position, price_step
from scripts.research.challenge_stock_causal_second_buy import (
    _ready_to_replay,
    evaluate_second_buy,
    prior_versions,
)

FIRST, SECOND = "000027.SZ", "601333.SH"


def test_prior_version_gate_requires_next_session_clock_and_selected_raw_match() -> None:
    decision = date(2026, 9, 28)
    tape = Tape(date(2026, 9, 24), (decision,), {})
    cutoff = datetime.fromisoformat("2026-09-28T09:15:00+08:00")
    earlier = cutoff - timedelta(microseconds=1)
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA raw;
            CREATE TABLE market.daily_bar(
                symbol TEXT, trade_date DATE, adjust_type TEXT, security_type TEXT,
                quality_status TEXT, is_suspect BOOLEAN, selected_raw_id BIGINT,
                open DECIMAL, high DECIMAL, low DECIMAL, close DECIMAL,
                volume DECIMAL, amount DECIMAL, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
            CREATE TABLE raw.daily_bar(
                id BIGINT, symbol TEXT, trade_date DATE, adjust_type TEXT, security_type TEXT,
                open DECIMAL, high DECIMAL, low DECIMAL, close DECIMAL,
                volume DECIMAL, amount DECIMAL, imported_at TIMESTAMPTZ
            );
        """)
        db.execute("""INSERT INTO market.daily_bar
            VALUES (?, ?, 'none', 'stock', 'trusted', false, 42, 3, 4, 2, 3, 100, 300, ?, ?)
        """, [FIRST, tape.review, earlier, earlier])
        db.execute("""INSERT INTO raw.daily_bar
            VALUES (42, ?, ?, 'none', 'stock', 3, 4, 2, 3, 100, 300, ?)
        """, [FIRST, tape.review, earlier])

        def check(change, expected):
            if change is not None:
                db.execute(*change)
            result = prior_versions(db, tape, [FIRST])
            row = result[FIRST, tape.review]
            assert row.cutoff == cutoff
            assert row.reason == expected
            assert _ready_to_replay(1, result) == (expected == "通过")
            assert not _ready_to_replay(0, result)

        check(None, "通过")
        check(("UPDATE market.daily_bar SET updated_at=?", [cutoff]), "市场版本不在截点前")
        db.execute("UPDATE market.daily_bar SET updated_at=?", [earlier])
        check(("UPDATE raw.daily_bar SET imported_at=?", [cutoff]), "选定原始行晚于市场版本")
        db.execute("UPDATE raw.daily_bar SET imported_at=?", [earlier])
        check(("UPDATE raw.daily_bar SET close=3.1",), "原始行缺失或价量不一致")
        check(("UPDATE raw.daily_bar SET close=3, volume=101",), "原始行缺失或价量不一致")
        check(("DELETE FROM market.daily_bar",), "缺市场行或版本时刻")


def _tape(*, second_close: str = "3.20") -> Tape:
    review = date(2026, 11, 27)
    days = tuple(review + timedelta(days=i) for i in range(1, 11))
    second_next = price_step(SECOND, D(second_close), rising=False)
    marks = {
        FIRST: ["5.50", "6.00", "6.30", "6.38", *["6.38"] * 7],
        SECOND: ["3.20", "3.20", "3.20", second_close, str(second_next), *["2.82"] * 6],
    }
    bars = {}
    for symbol, rows in marks.items():
        prior = D(rows[0])
        for i, (day, value) in enumerate(zip((review, *days), rows, strict=True)):
            close = D(value)
            low = D("5.25") if symbol == FIRST and i == 1 else close
            bars[symbol, day] = SimpleNamespace(
                close=close, low=low, high=close, open=close, volume=100,
                limit_down=price_step(symbol, prior, rising=False),
                limit_up=price_step(symbol, prior, rising=True), is_suspended=False,
                special_treatment_status="normal",
            )
            prior = close
    return Tape(review, days, bars)


def test_second_buy_recomputes_reach_risk_and_cash_from_prior_snapshot() -> None:
    held, candidate = Position(FIRST, 100, D("6.38")), Position(SECOND, 100, D("3.20"))
    snapshot = SecondBuySnapshot(held, 2, candidate, D("2.82"), D("99469.969182"),
                                 D("100107.969182"), D(0), date(2026, 12, 3))
    allowed = evaluate_second_buy(snapshot)
    assert (allowed.reason, allowed.valid_opens) == ("research_buy", 2)
    assert (allowed.ceiling, allowed.reserve) == (D("0.293018914198"), D("287.016553"))
    highest = replace(snapshot, candidate=replace(candidate, close=D("3.35")))
    blocked = evaluate_second_buy(highest)
    assert (blocked.reason, blocked.ceiling) == ("path_risk", D("0.300564919470"))
    assert evaluate_second_buy(replace(snapshot, held_age=1)).reason == "age_window"
    assert evaluate_second_buy(replace(snapshot, maximum_valid_opens=1)).reason == "buy_window"
    no_touch = replace(snapshot, candidate=replace(candidate, close=D("3.49")))
    assert evaluate_second_buy(no_touch).reason == "out_of_reach"
    above_band = replace(snapshot, candidate=replace(candidate, close=D("1.00")))
    assert evaluate_second_buy(above_band).reason == "out_of_reach"
    assert evaluate_second_buy(replace(snapshot, cash=D("280"))).reason == "buy_budget"
    prior_breach = replace(snapshot, drawdown_ceiling=D("0.30"))
    assert evaluate_second_buy(prior_breach).reason == "historical_drawdown"
    assert evaluate_second_buy(replace(snapshot, peak_ceiling=D("145000"))).reason == "path_risk"


def test_order_selection_cannot_read_today_or_any_future_bar() -> None:
    full = _tape()
    index = 3
    today = full.days[index]

    class BeforeOpening(dict):
        def get(self, key, default=None):
            assert key[1] < today
            return super().get(key, default)

        def __getitem__(self, key):
            assert key[1] < today
            return super().__getitem__(key)

    tape = replace(full, bars=BeforeOpening(full.bars))
    account = Account(cash=D("99469.969182"), holdings=(Holding(FIRST, 100, 0),),
                      peak_ceiling=D("100107.969182"))
    plans = (Plan(SECOND, D("2.82")),)
    order, next_candidate, items = _select_with_second_buy(
        tape, plans, account, index, 30, evaluate_second_buy,
    )
    assert (order.symbol, order.expires, next_candidate) == (SECOND, index + 1, 1)
    assert [(item.previous_day, item.reference_close, item.held_age) for item in items] == [
        (full.days[index - 1], D("3.20"), 2),
    ]
    with pytest.raises(ValueError, match="invalid second-buy validity"):
        _select_with_second_buy(tape, plans, account, index, 30,
                                lambda _: SecondBuyDecision("bad", valid_opens=999))
    with pytest.raises(ValueError, match="invalid second-buy risk bound"):
        bad = replace(items[0].decision, ceiling=D("0.30"))
        _select_with_second_buy(tape, plans, account, index, 30, lambda _: bad)
    exhausted = replace(account, cash=D("280"))
    with pytest.raises(ValueError, match="invalid second-buy cash reserve"):
        _select_with_second_buy(tape, plans, exhausted, index, 30, lambda _: items[0].decision)


def test_changing_later_bars_changes_fills_without_changing_prior_decision() -> None:
    tape = _tape()
    plans = (Plan(FIRST, D("5.25")), Plan(SECOND, D("2.82")))
    day = tape.days[3]
    changed = dict(tape.bars)
    flat = tape.bars[SECOND, tape.days[2]]
    for session in tape.days[3:]:
        changed[SECOND, session] = flat

    def after_first_buy(sample: Tape):
        return [path for path in replay(sample, plans, refusals=30, second_buy=evaluate_second_buy)
                if any(r.day == day and r.decision.valid_opens for r in path.second_buy_reviews)]

    old, new = after_first_buy(tape), after_first_buy(replace(tape, bars=changed))
    assert old and new
    assert {r for path in old for r in path.second_buy_reviews if r.day <= day} == {
        r for path in new for r in path.second_buy_reviews if r.day <= day
    }
    assert any(path.maximum_positions == 2 for path in old)
    assert all(path.maximum_positions == 1 for path in new)


def test_replay_from_empty_waits_adds_one_lot_and_eventually_returns_to_cash() -> None:
    plans = (Plan(FIRST, D("5.25")), Plan(SECOND, D("2.82")))
    tape = _tape()
    paths = list(replay(tape, plans, refusals=30, second_buy=evaluate_second_buy))
    result = next(path for path in paths if path.maximum_positions == 2 and not path.holdings)
    attempts = {a.day: a for a in result.attempts}
    assert [x.decision.reason for x in result.second_buy_reviews] == [
        "age_window", "age_window", "research_buy",
    ]
    first_open, next_open = tape.days[3:5]
    assert (attempts[first_open].status, attempts[first_open].fill_quantity) == (
        "outside_price_band", 0,
    )
    assert attempts[next_open].fill_quantity == 100
    assert attempts[next_open].cash == D("99182.952629")
    assert len({a.day for a in result.attempts}) == len(result.attempts)
    sales = [a.order.symbol for a in result.attempts if a.order.side == "sell" and a.fill_quantity]
    assert sales == [FIRST, SECOND]
    assert result.cash == result.equity == D("100092.438625")
    assert any(path.maximum_positions == 0 and path.cash == D("100000") for path in paths)
    assert all("second_buy_reviews" not in packed for key, packed in
               summarize(tape, plans).items() if key.endswith("_path"))

    unfunded = list(replay(_tape(second_close="3.35"), plans, refusals=30,
                           second_buy=evaluate_second_buy))
    rejected = [path for path in unfunded if any(
        review.decision.reason == "path_risk" and review.day == first_open
        for review in path.second_buy_reviews
    )]
    assert rejected
    assert all(a.day != first_open for path in rejected for a in path.attempts)
