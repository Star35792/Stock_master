import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.research import (
    observe_etf_cash_floor as comparison,
    observe_etf_trend as trend_observer,
)


@pytest.fixture
def market(monkeypatch):
    end = comparison.END
    background = [end - timedelta(days=offset) for offset in reversed(range(200))]
    review, entry, trigger, rejected, sold, next_open = [
        date(2026, 12, day) for day in (9, 10, 11, 14, 15, 16)
    ]
    days = [review, entry, trigger, rejected, sold, next_open]
    closes = [(Decimal(4), Decimal(4))] * len(background) + [
        tuple(map(Decimal, pair)) for pair in (
            ("4", "4"), ("4.100", "4.399"), ("4.399", "4.500"),
            ("4.050", "4.100"), ("4.090", "4.120"), ("4.120", "4.100"),
        )
    ]
    bars = [
        SimpleNamespace(
            trade_date=day, symbol=comparison.SYMBOL, security_type="etf", adjust_type="none",
            open=opened, close=close, low=min(opened, close), high=max(opened, close),
            limit_up=None, limit_down=None,
        )
        for day, (opened, close) in zip(background + days, closes, strict=True)
    ]

    def window(_connection, clock):
        local = clock.astimezone(comparison.SHANGHAI)
        today = local.date()
        through = today if local >= comparison.session_settle_at(today) else today - timedelta(1)
        sessions = [day for day in background + days if day <= through]
        return trend_observer.ObservationWindow(
            local, through, background + days, sessions, {review: entry}, days[1:],
            [bar for bar in bars if bar.trade_date <= through], [],
        )

    monkeypatch.setattr(comparison, "_read_observation_window", window)
    monkeypatch.setattr(comparison, "_bar_availability", lambda _, through, now: {
        day: trend_observer.BarEvidence(
            comparison.session_settle_at(day), 1, ("sina", "tencent"), "announcement",
        ) for day in days if day <= through
    })
    monkeypatch.setattr(comparison, "_action_availability", lambda *_: {})
    return days


@pytest.fixture
def seal(monkeypatch, tmp_path):
    class WallClock(datetime):
        instant = None

        @classmethod
        def now(cls, tz):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(trend_observer, "datetime", WallClock)

    def run(day, *, record=False, now=None, protocol=comparison.CASH_FLOOR, path=tmp_path):
        WallClock.instant = now if now is not None else comparison.session_settle_at(day)
        return comparison.observe_cash_floor(
            None, now=WallClock.instant, receipt_dir=path, record=record, comparison=protocol,
        )

    return run


def test_each_close_is_sealed_and_risk_exit_retries_keep_the_original_order(
    market, seal, tmp_path,
) -> None:
    review, entry, trigger, rejected, sold, _ = market
    result = seal(review, record=True)
    assert result["sealed_closes"] == 1
    assert result["precommitted_shadow_sessions"] == 0

    holding = seal(entry)["next_plan_to_seal"]["portfolios"]
    assert {plan["action"] for plan in holding.values()} == {"no_order"}
    assert holding["cash"]["total_equity"] == 100_000
    seal(entry, record=True)

    plan_at_trigger = seal(trigger)["next_plan_to_seal"]["portfolios"]["cash_floor_exit"]
    assert plan_at_trigger["action"] == "new_sell"
    assert plan_at_trigger["cash_floor_trigger_date"] == trigger
    order = plan_at_trigger["pending_order"]["order"]
    assert order["signal_date"] == trigger
    assert order["execution_date"] == rejected
    assert order["quantity_delta"] == -2300
    seal(trigger, record=True)
    receipt = tmp_path / f"{trigger}.json"
    original = receipt.read_bytes()

    retry = seal(rejected)["next_plan_to_seal"]["portfolios"]["cash_floor_exit"]
    assert retry["action"] == "pending_sell"
    assert retry["pending_order"]["order"] == order
    assert retry["pending_order"]["next_execution_date"] == sold
    assert retry["failed_sell_attempts"] == 1
    assert retry["last_sell_rejection"]["trade_date"] == rejected
    seal(rejected, record=True)

    completed = seal(sold)
    assert completed["completed_shadow_sessions"] == completed["precommitted_shadow_sessions"] == 4
    assert completed["sealed_closes"] == 4
    assert completed["scenarios"]["cash_floor_exit"]["simulated_trades"] == 2
    assert completed["scenarios"]["cash_floor_exit"]["pending_sell_orders"] == 0
    assert completed["scenarios"]["cash_floor_exit"]["unresolved_cash_floor_exits"] == 0
    assert completed["scenarios"]["cash"]["return"] == 0
    assert not completed["checkpoint_results"][60]["complete"]
    assert not completed["checkpoint_results"][252]["complete"]
    assert receipt.read_bytes() == original


def test_missing_no_order_receipt_cuts_comparison_even_after_a_later_risk_trigger(
    market, seal, tmp_path,
) -> None:
    review, entry, trigger, _, _, _ = market
    seal(review, record=True)
    assert seal(entry)["precommitted_shadow_sessions"] == 1
    observed = seal(trigger)
    assert observed["status"] == "retrospective_replay_missing_receipt"
    assert observed["first_missing_receipt_open"] == trigger
    assert observed["precommitted_shadow_sessions"] == 1
    assert observed["completed_shadow_sessions"] == 2
    assert observed["scenarios"]["cash_floor_exit"]["pending_sell_orders"] == 0
    assert observed["retrospective_replay_scenarios"]["cash_floor_exit"]["pending_sell_orders"] == 1
    with pytest.raises(ValueError, match="earlier daily close"):
        seal(trigger, record=True)
    assert sorted(path.name for path in tmp_path.glob("*.json")) == [f"{review}.json"]


def test_seal_deadline_precedes_open_and_does_not_advance_ledger(market, seal, tmp_path) -> None:
    review, entry, *_ = market
    auction_start = comparison._deadline(entry)
    view = seal(review, now=auction_start)
    assert view["completed_shadow_sessions"] == 0
    assert view["next_plan_to_seal"] is None
    with pytest.raises(ValueError, match="receipt window is closed"):
        seal(review, record=True, now=auction_start)
    assert not list(tmp_path.glob("*.json"))


def test_first_close_requires_the_trusted_next_open_and_no_silent_restart(
    market, seal, monkeypatch,
) -> None:
    review, entry, *_ = market
    read_window = comparison._read_observation_window

    def without_next_open(connection, now):
        window = read_window(connection, now)
        return replace(window, all_sessions=window.sessions, entry_by_review={}, cohort=[])

    monkeypatch.setattr(comparison, "_read_observation_window", without_next_open)
    assert seal(review)["status"] == "waiting_for_next_calendar_session"
    with pytest.raises(ValueError, match="official next opening is unavailable"):
        seal(review, record=True)

    def revised_start(connection, now):
        window = read_window(connection, now)
        return replace(window, entry_by_review={entry: market[2]}, cohort=market[2:])

    monkeypatch.setattr(comparison, "_read_observation_window", revised_start)
    with pytest.raises(ValueError, match="registered starting pair"):
        seal(entry)


def test_exact_risk_limit_day_is_counted_and_later_recovery_does_not_clear_it(
    market, seal, monkeypatch,
) -> None:
    review, entry, recovered, *_ = market
    seal(review, record=True)
    run_books = comparison._run_books

    def test_loss(*args):
        results = run_books(*args)
        fixed = results["fixed_10"]
        results["fixed_10"] = replace(fixed, equity_curve=[
            replace(point, total_equity=Decimal(70000)) if point.trade_date == entry else point
            for point in fixed.equity_curve
        ])
        return results

    monkeypatch.setattr(comparison, "_run_books", test_loss)
    for day in (entry, recovered):
        report = seal(day)
        assert report["status"] == "risk_limit_breached"
        assert report["precommitted_shadow_sessions"] == 1
        fixed = report["scenarios"]["fixed_10"]
        assert fixed["risk_limit_breached"]
        assert fixed["first_risk_limit_breach"] == {
            "trade_date": entry, "equity": Decimal(70000), "peak_equity": Decimal(100000),
        }
    with pytest.raises(ValueError, match="reached the 30% drawdown limit"):
        seal(entry, record=True)


def test_turnover_roster_uses_the_same_first_order_and_separate_receipts(market, seal, tmp_path):
    review, entry, *_ = market
    legacy = seal(review, record=True, path=tmp_path / "legacy")
    turnover = seal(review, record=True, protocol=comparison.TURNOVER, path=tmp_path / "turnover")
    assert legacy["protocol"] == comparison.PROTOCOL
    assert list(legacy["target_weights"]) == ["fixed_10", "cash_floor_exit", "cash"]
    assert legacy["implementation_sha256"] != turnover["implementation_sha256"]
    assert turnover["roster"]["filter_buys"]["minimum_add_notional"] == Decimal("3333.34")
    assert turnover["roster"]["hold_10"]["one_entry_only"]
    candidates = {
        name for name, rules in turnover["roster"].items()
        if rules["stops_comparison_on_risk_limit"]
    }
    assert candidates == {"fixed_10", "cash_floor_exit", "filter_buys"}
    contents = json.loads((tmp_path / "turnover" / f"{review}.json").read_bytes())
    plan = contents["plan"]
    assert plan["roster_sha256"] == turnover["roster_sha256"]
    assert plan["portfolios"]["fixed_10"] == plan["portfolios"]["filter_buys"]
    assert plan["portfolios"]["fixed_10"] == plan["portfolios"]["hold_10"]
    assert plan["portfolios"]["fixed_10"]["pending_order"]["next_execution_date"] == str(entry)
    with pytest.raises(ValueError, match="receipt plan conflicts"):
        seal(review, protocol=comparison.TURNOVER, path=tmp_path / "legacy")


def test_later_review_filters_only_small_add_and_never_reissues_passive_entry(
    market, seal, monkeypatch,
):
    review, entry, trigger, next_open, *_ = market
    read_window = comparison._read_observation_window

    def falling_window(connection, now):
        window = read_window(connection, now)
        changed = {entry: ("4", "4"), trigger: ("3.900", "3.800")}
        bars = []
        for bar in window.bars:
            if bar.trade_date in changed:
                opened, close = map(Decimal, changed[bar.trade_date])
                bar = SimpleNamespace(**(vars(bar) | {
                    "open": opened, "close": close, "low": close, "high": opened,
                }))
            bars.append(bar)
        return replace(window, bars=bars, entry_by_review={review: entry, trigger: next_open})

    monkeypatch.setattr(comparison, "_read_observation_window", falling_window)
    protocol = comparison.TURNOVER
    seal(review, record=True, protocol=protocol)
    seal(entry, record=True, protocol=protocol)
    report = seal(trigger, protocol=protocol)
    plans = report["next_plan_to_seal"]["portfolios"]
    assert plans["fixed_10"]["pending_order"]["order"]["quantity_delta"] == 100
    assert plans["filter_buys"]["action"] == plans["hold_10"]["action"] == "no_order"
    assert plans["filter_buys"]["pending_order"] is None
    assert report["scenarios"]["hold_10"]["initial_entry"]["status"] == "filled"
    assert report["turnover_differences"]["hold_10"]["reference_initial_entry"] == "filled"


def test_passive_first_rejection_remains_cash_even_on_later_review(market, seal, monkeypatch):
    review, entry, trigger, next_open, *_ = market
    read_window = comparison._read_observation_window

    def unfilled_window(connection, now):
        window = read_window(connection, now)
        bars = [
            SimpleNamespace(**(vars(bar) | {"open": Decimal("4.400"), "high": Decimal("4.400")}))
            if bar.trade_date == entry else bar for bar in window.bars
        ]
        return replace(window, bars=bars, entry_by_review={review: entry, trigger: next_open})

    monkeypatch.setattr(comparison, "_read_observation_window", unfilled_window)
    protocol = comparison.TURNOVER
    seal(review, record=True, protocol=protocol)
    seal(entry, record=True, protocol=protocol)
    report = seal(trigger, protocol=protocol)
    passive = report["scenarios"]["hold_10"]
    assert passive["initial_entry"]["status"] == "blocked"
    assert passive["initial_entry"]["rejection"]["trade_date"] == entry
    assert passive["initial_entry"]["rejection"]["next_execution_date"] is None
    assert passive["final_equity"] == 100_000
    assert passive["simulated_trades"] == passive["fees_and_modeled_slippage"] == 0
    assert report["turnover_differences"]["hold_10"]["reference_initial_entry"] == "blocked"
    plans = report["next_plan_to_seal"]["portfolios"]
    assert plans["fixed_10"]["action"] == plans["filter_buys"]["action"] == "new_buy"
    assert plans["hold_10"]["action"] == "no_order"


def test_only_candidate_breach_ends_the_turnover_receipt_chain(market, seal, monkeypatch, tmp_path):
    review, entry, trigger, *_ = market
    run_books = comparison._run_books

    def terminal_losses(*args):
        results = run_books(*args)
        for book, day in (("hold_10", entry), ("filter_buys", trigger)):
            result = results[book]
            results[book] = replace(result, equity_curve=[
                replace(point, total_equity=Decimal(70000)) if point.trade_date == day else point
                for point in result.equity_curve
            ])
        return results

    monkeypatch.setattr(comparison, "_run_books", terminal_losses)
    protocol = comparison.TURNOVER
    seal(review, record=True, protocol=protocol)
    passive_failure = seal(entry, record=True, protocol=protocol)
    assert passive_failure["status"] == "shadow_observation"
    assert passive_failure["sealed_closes"] == 2
    assert passive_failure["scenarios"]["hold_10"]["first_risk_limit_breach"]["trade_date"] == entry
    assert passive_failure["turnover_differences"]["hold_10"]["reference_risk_limit_breached"]
    candidate_failure = seal(trigger, protocol=protocol)
    assert candidate_failure["status"] == "risk_limit_breached"
    assert candidate_failure["precommitted_shadow_sessions"] == 2
    assert candidate_failure["scenarios"]["filter_buys"]["risk_limit_breached"]
    with pytest.raises(ValueError, match="reached the 30% drawdown limit"):
        seal(trigger, record=True, protocol=protocol)
    without_receipts = seal(trigger, protocol=protocol, path=tmp_path / "unsealed")
    assert without_receipts["status"] == "retrospective_replay_missing_receipt"
    assert not without_receipts["scenarios"]
    assert without_receipts["retrospective_replay_scenarios"]["filter_buys"]["risk_limit_breached"]
    with pytest.raises(ValueError, match="earlier daily close"):
        seal(trigger, record=True, protocol=protocol, path=tmp_path / "unsealed")
