import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.research import observe_etf_trend as observation


@pytest.fixture
def market(monkeypatch):
    end = observation.END
    historical = [end - timedelta(days=offset) for offset in reversed(range(219))]
    fork = [end + timedelta(days=offset) for offset in (3, 4, 5)]
    sessions = historical + fork
    bars = [
        SimpleNamespace(
            symbol=observation.SYMBOL, trade_date=day, security_type="etf", adjust_type="none",
            open=Decimal("4"), high=Decimal("4.2"), low=Decimal("3.9"), close=Decimal("4"),
            limit_up=None, limit_down=None,
        )
        for day in sessions
    ]
    bars[-3].close = Decimal("4.05")
    bars[-2].open = Decimal("4.20")
    repo = SimpleNamespace(
        load_execution_calendar=lambda **_: {observation.SYMBOL: sessions},
        list_daily_bars=lambda end_date, **_: [bar for bar in bars if bar.trade_date <= end_date],
        list_corporate_actions=lambda **_: [],
    )
    monkeypatch.setattr(observation, "WarmResearchReadRepository", lambda _: repo)
    snapshot = observation._snapshot(bars, [], sessions, end)
    monkeypatch.setattr(observation, "BASELINE_SHA", snapshot["sha256"])
    monkeypatch.setattr(observation, "_bar_availability", lambda _, through, now: {
        day: observation.BarEvidence(
            observation.session_settle_at(day), 1, ("sina", "tencent"), "notice",
        ) for day in fork if day <= through
    })
    monkeypatch.setattr(observation, "_action_availability", lambda *_: {})
    return bars, fork


def test_first_decision_does_not_see_next_open_and_missing_receipt_is_not_counted(
    market, tmp_path,
) -> None:
    _, (review, opening, _) = market
    planned = observation.observe(
        None, now=observation.session_settle_at(review), receipt_dir=tmp_path,
    )
    assert planned["status"] == "awaiting_open"
    assert planned["completed_shadow_sessions"] == 0
    plan = planned["reviews"][0]["plan"]
    assert plan["first_open"] == opening
    assert plan["orders"]["trend"]["quantity_delta"] == 7400
    assert plan["orders"]["rebalance"]["quantity_delta"] == 7400
    observed = observation.observe(
        None, now=observation.session_settle_at(opening), receipt_dir=tmp_path,
    )
    assert observed["reviews"][0]["plan"] == plan
    assert observed["status"] == "retrospective_replay_missing_receipt"
    assert observed["scenarios"] == {}
    assert observed["retrospective_replay_scenarios"]["trend"]["simulated_trades"] == 1
    assert observed["completed_shadow_sessions"] == 1
    assert observed["precommitted_shadow_sessions"] == 0
    assert observed["first_missing_receipt_open"] == opening
    assert list(tmp_path.iterdir()) == []


def test_pre_auction_receipt_is_immutable_and_uses_the_actual_clock(
    market, tmp_path, monkeypatch,
) -> None:
    _, (review, opening, _) = market
    close = observation.session_settle_at(review)
    now = close + timedelta(minutes=5)

    class WallClock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(observation, "datetime", WallClock)
    kwargs = dict(now=now, receipt_dir=tmp_path, record=True)
    first = observation.observe(None, **kwargs)
    second = observation.observe(None, **kwargs)
    assert first["reviews"] == second["reviews"]
    receipt = tmp_path / f"{review.isoformat()}.json"
    assert list(tmp_path.iterdir()) == [receipt]
    contents = receipt.read_bytes()
    now = observation.session_settle_at(opening)
    observed = observation.observe(None, now=now, receipt_dir=tmp_path)
    assert observed["precommitted_shadow_sessions"] == 1
    assert observed["scenarios"]["trend"]["simulated_trades"] == 1
    assert not observed["checkpoint_results"][60]["complete"]
    with pytest.raises(ValueError, match="window is closed"):
        observation.observe(None, **{**kwargs, "now": now})
    assert receipt.read_bytes() == contents


def test_missing_future_bar_and_old_snapshot_change_fail_closed(market, tmp_path) -> None:
    bars, (_, opening, _) = market
    bars.pop(-2)
    kwargs = dict(now=observation.session_settle_at(opening), receipt_dir=tmp_path)
    blocked = observation.observe(None, **kwargs)
    assert blocked["status"] == "market_data_gap"
    assert blocked["missing_dates"] == [opening]
    assert "scenarios" not in blocked
    bars[0].close += Decimal("0.001")
    with pytest.raises(ValueError, match="frozen historical market snapshot changed"):
        observation.observe(None, **kwargs)


def test_receipt_cannot_predate_market_publication(market, tmp_path, monkeypatch) -> None:
    _, (review, opening, _) = market
    settled = observation.session_settle_at(review)
    published = settled + timedelta(hours=2)
    monkeypatch.setattr(observation, "_bar_availability", lambda *_: {
        review: observation.BarEvidence(published, 1, ("sina", "tencent"), "notice")
    })
    preview = observation.observe(None, now=published, receipt_dir=tmp_path)
    path = tmp_path / f"{review.isoformat()}.json"
    path.write_text(json.dumps({
        "plan": preview["reviews"][0]["plan"],
        "recorded_at": (settled + timedelta(minutes=5)).isoformat(),
    }, default=str), encoding="utf-8")
    with pytest.raises(ValueError, match="outside the decision window"):
        observation.observe(None, now=observation.session_settle_at(opening), receipt_dir=tmp_path)
