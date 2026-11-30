from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.research import observe_etf_deadline as observer
from scripts.research.challenge_deposit_benchmark import Quote, RateTable
from scripts.research.challenge_etf_intraday_exit import Mark
from scripts.research.observe_etf_trend import BarEvidence, ObservationWindow


@pytest.fixture
def scenario(monkeypatch):
    def fake_window(connection, now):
        calendar = [observer.END, observer.FIRST_REVIEW, observer.FIRST_OPEN,
                    observer.FIRST_OPEN + timedelta(days=1)]
        days = [day for day in calendar if day <= now.date()]
        price = Decimal("4.018")
        bars = [SimpleNamespace(trade_date=day, symbol="510300.SH", security_type="etf",
                                adjust_type="none", is_suspended=False,
                                open=price, high=price, low=price, close=price,
                                limit_up=None, limit_down=None) for day in days]
        review = {observer.FIRST_REVIEW: observer.FIRST_OPEN}
        return ObservationWindow(now, now.date(), calendar, days, review, calendar[2:], bars, [])

    def bar_proofs(connection, last, now):
        return {day: BarEvidence(observer.session_settle_at(day), 1, ("a", "b"), "n")
                for day in (observer.FIRST_REVIEW, observer.FIRST_OPEN) if day <= last}

    def seal(path, plan, available, opening):
        payload = observer._json({"plan": plan, "recorded_at": (available + timedelta(
            minutes=1,
        )).isoformat()})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return observer._digest(payload)

    monkeypatch.setattr(observer, "_record_receipt", seal)
    monkeypatch.setattr(observer, "_read_observation_window", fake_window)
    monkeypatch.setattr(observer, "_bar_availability", bar_proofs)
    monkeypatch.setattr(observer, "_action_availability", lambda *args: {})
    monkeypatch.setattr(observer, "_snapshot", lambda *args: {"sha256": str(args[-1])})
    monkeypatch.setattr(observer, "_implementation_digest", lambda *args: "implementation")


def clock(day):
    return datetime.combine(day, time(18), tzinfo=observer.SHANGHAI)


def test_preregister_is_not_a_first_trade_and_binds_the_basis(tmp_path, scenario):
    before = clock(observer.END + timedelta(days=1))
    row = observer.observe(None, now=before, receipt_dir=tmp_path, register=True)

    assert row["status"] == "waiting_for_first_review"
    assert row["registration_sha256"] and row["bank_mode"] == observer.BANK_MODE
    assert row["observed_openings"] == row["sealed_daily_closes"] == 0
    assert [p.name for p in tmp_path.iterdir()] == ["registration.json"]
    same = observer.observe(None, now=before, receipt_dir=tmp_path)
    assert same["registration_sha256"] == row["registration_sha256"]


def test_only_the_receipted_open_qualifies_and_first_bank_maturity_is_locked(tmp_path, scenario):
    observer.observe(None, now=clock(observer.END + timedelta(days=1)), receipt_dir=tmp_path,
                     register=True)
    draft = observer.observe(None, now=clock(observer.FIRST_REVIEW), receipt_dir=tmp_path)
    plan = draft["next_plan_to_seal"]
    assert plan["trade_orders"][0]["order"]["quantity_delta"] == 1300
    assert plan["bank_contracts"]["core_deposit"]["state"] == "planned"
    assert plan["bank_contracts"]["core_deposit"]["term_maturity"] == date(2027, 12, 10)
    assert plan["planned_bank_transfer"] is None
    sealed = observer.observe(None, now=clock(observer.FIRST_REVIEW), receipt_dir=tmp_path,
                              record=True)
    assert sealed["sealed_daily_closes"] == 1 and sealed["qualified_openings"] == 0
    first = observer.observe(None, now=clock(observer.FIRST_OPEN), receipt_dir=tmp_path)
    assert first["status"] == "shadow_observation" and first["qualified_openings"] == 1
    assert first["next_plan_to_seal"]["predecessor_sha256"] == first["receipts"][0]["sha256"]
    assert first["next_plan_to_seal"]["bank_contracts"]["core_deposit"]["state"] == "open"
    assert len(first["qualified_comparison"]) == 3


def test_past_open_without_receipt_remains_unqualified(tmp_path, scenario):
    observer.observe(None, now=clock(observer.END + timedelta(days=1)), receipt_dir=tmp_path,
                     register=True)
    late = observer.observe(None, now=clock(observer.FIRST_OPEN), receipt_dir=tmp_path)
    assert late["status"] == "retrospective_replay_missing_receipt"
    assert late["observed_openings"] == 1 and late["qualified_openings"] == 0
    assert late["next_plan_to_seal"] is None
    with pytest.raises(ValueError, match="earlier close lacks a timely receipt"):
        observer.observe(None, now=clock(observer.FIRST_OPEN), receipt_dir=tmp_path, record=True)


def test_bank_term_uses_rollover_without_reading_later_rates_and_drawdown_equality_trips():
    day = date(2026, 12, 10)
    rates = RateTable([
        Quote(date(2026, 12, 1), Decimal("0.05"), Decimal("1"), Decimal("2")),
        Quote(date(2027, 12, 10), Decimal("0.05"), Decimal("1"), Decimal("3")),
    ])
    terms = observer.bank_contract(day, Decimal(90000), date(2027, 12, 10), rates)
    assert terms["principal"] == Decimal(91800) and terms["annual_rate_pct"] == Decimal(2)
    assert terms["term_maturity"] == date(2028, 12, 10)
    next_day = day + timedelta(days=1)
    assert observer.first_risk_day([Mark(day, "peak", Decimal(100000)),
                                    Mark(next_day, "low", Decimal(70000))]) == next_day
