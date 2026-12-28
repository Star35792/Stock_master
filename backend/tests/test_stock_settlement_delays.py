from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import ExDateEvent, StockExecutionStress, UnsettledStockAction
from app.portfolio import PortfolioConstraints
from scripts.research import challenge_stock_settlement_delays as study
from scripts.research.stock_suspension_ledger import Ledger, Sources, state, terms

DAYS = [date(2023, 2, 6)+timedelta(days=i) for i in range(5)]
S, OTHER = "600001.SH", "600002.SH"
EX = S, DAYS[2]
RESUME = S, DAYS[4]


def setup_case(*, mode="floor", defer=True, **changes):
    action = Row(**{
        "id": 42, "symbol": S, "ex_date": DAYS[2], "action_type": "mixed",
        "cash_dividend": D("0.06002"), "bonus_share_ratio": D("0.20008"),
        "transfer_share_ratio": None, "rights_issue_ratio": None, "rights_issue_price": None,
        "split_ratio": None, "source_name": "issuer", "record_date": DAYS[1],
        "payment_date": None, **changes,
    })
    statuses, quotes, audit = {}, {}, {}
    calendar = {S: [DAYS[i] for i in (0, 1, 4)], OTHER: DAYS}
    for s in calendar:
        for d in DAYS:
            normal = d in calendar[s]
            audit[s, d] = "normal" if normal else "suspended"
            statuses[s, d] = [(audit[s, d], "market", 8, DAYS[0], None)]
            if normal:
                quotes[s, d] = Row(
                    symbol=s, trade_date=d, open=D(10), close=D(10), limit_up=D(11),
                    limit_down=D(9), adjust_type="none", security_type="stock",
                    quality_status="trusted", source_name="market", is_suspect=False,
                    is_suspended=False,
                )
    events = {d: {} for d in DAYS}
    events[DAYS[2]][S] = ExDateEvent(D(0), D(0), "unsupported")
    inputs = Row(
        audit=Row(status=audit), marks={}, quotes=quotes, calendar=calendar,
        suspended_days={EX, (S, DAYS[3])},
    )
    return Ledger(
        events=events, industries={d: {S: "one", OTHER: "two"} for d in DAYS},
        tax_rate=D("0.20"), use_plan_quantities=True,
        stress=StockExecutionStress(fractional=mode, decline_rights=True) if defer else None,
        inputs=inputs, facts=Sources(statuses, {EX: [action]}, "fixture"), days=DAYS, defer=defer,
    )


def run(ledger, sell=False):
    engine = DailyEventBacktestEngine(
        initial_cash=D(10000), commission_rate=D(0), slippage_bps=D(0),
        portfolio_constraints=PortfolioConstraints(
            max_symbol_weight=D(1), max_industry_weight=D(1), cash_reserve_rate=D(0),
        ),
    )
    signals = [TargetWeightSignal(DAYS[0], S, D(1))]
    if sell:
        signals.append(TargetWeightSignal(DAYS[1], S, D(0)))
    return engine.run(
        bars=list(ledger.inputs.quotes.values()), signals=signals,
        execution_calendar=ledger.inputs.calendar, stock_scenario=ledger,
    )


@pytest.mark.parametrize(("mode", "added"), [("floor", 200), ("ceil", 201)])
def test_real_engine_frozen_marks_and_deferred_distribution(mode, added):
    ledger = setup_case(mode=mode)
    result = run(ledger)
    ledger.verify(result)
    item, = ledger.completed
    assert item["suspended_sessions"] == item["deferred_sessions"] == 2
    assert item["released"] == DAYS[4] and item["last_quote"] == DAYS[1]
    assert (item["held"], item["added"]) == (1000, added)
    assert (item["gross"], item["tax"], item["cash_due"]) == (D("60.02"), 12, D("48.02"))
    assert [p.total_equity for p in result.equity_curve[:4]] == [10000]*4
    assert len(result.trades) == 1 and result.trades[0].cash_after == 0
    assert result.final_equity == 10000 + 10*added + D("48.02")
    assert ledger.events[DAYS[2]][S].kind == "unsupported"
    assert ledger.applied[DAYS[4]][S].kind == "mixed"


def test_original_block_and_resumption_fills_are_never_hidden():
    with pytest.raises(UnsettledStockAction, match="missing ex-date"):
        run(setup_case(defer=False))
    ledger = setup_case(record_date=None)
    result = run(ledger, sell=True)
    assert result.trades[-1].trade_date == DAYS[4]
    with pytest.raises(UnsettledStockAction, match="unverified resumption"):
        ledger.verify(result)


@pytest.mark.parametrize("change", [
    dict(record_date=DAYS[0]), dict(record_date=DAYS[2]), dict(payment_date=DAYS[0]),
    dict(payment_date=DAYS[-1]+timedelta(days=1)), dict(source_name=" "),
    dict(id=None), dict(action_type="cash_dividend"), dict(split_ratio=D("1.1")),
    dict(rights_issue_price=D("2.3")), dict(bonus_share_ratio=D("-0.1")),
    dict(transfer_share_ratio=D("NaN")), dict(cash_dividend=D("-1")),
])
def test_unverified_ownership_terms_or_dates_block(change):
    with pytest.raises(UnsettledStockAction):
        run(setup_case(**change))


def test_missing_duplicate_or_overlapping_action_does_not_settle():
    ledger = setup_case()
    ledger.facts.actions[EX] *= 2
    with pytest.raises(UnsettledStockAction, match="ambiguous"):
        terms(ledger.facts, EX)
    ledger.facts.actions.clear()
    with pytest.raises(UnsettledStockAction, match="ambiguous"):
        terms(ledger.facts, EX)
    ledger = setup_case()
    ledger.facts.actions[S, DAYS[3]] = ledger.facts.actions[EX]
    with pytest.raises(UnsettledStockAction, match="overlapping"):
        run(ledger)


@pytest.mark.parametrize("record", [
    [], [("suspended", "a", 1, DAYS[0], None)]*2,
    [("delisted", "a", 1, DAYS[0], None)], [("unknown", "a", 1, DAYS[0], None)],
    [("suspended", " ", 1, DAYS[0], None)], [("suspended", "a", 0, DAYS[0], None)],
    [("suspended", "a", 1, DAYS[3], None)], [("suspended", "a", 1, DAYS[0], DAYS[2])],
])
def test_missing_conflicting_or_out_of_lifetime_status(record):
    ledger = setup_case()
    ledger.facts.states[EX] = record
    with pytest.raises(UnsettledStockAction):
        run(ledger)


def test_conflicting_bar_synthetic_mark_no_prior_or_untrusted_resume():
    for target in ("quotes", "marks"):
        ledger = setup_case()
        getattr(ledger.inputs, target)[EX] = ledger.inputs.quotes[RESUME]
        with pytest.raises(UnsettledStockAction):
            state(ledger.facts, ledger.inputs, EX)
    for bad in (None, "bar", "status", "prior"):
        ledger = setup_case()
        if bad is None:
            del ledger.inputs.quotes[RESUME]
        elif bad == "bar":
            ledger.inputs.quotes[RESUME].is_suspect = True
        elif bad == "prior":
            ledger.inputs.quotes[S, DAYS[1]].close = D(0)
        else:
            ledger.inputs.audit.status[RESUME] = "conflict"
        with pytest.raises(UnsettledStockAction):
            ledger.start(*EX, 1000)
            ledger.advance(S, DAYS[4], {S: 1000})


def test_unheld_event_is_ignored_but_unresolved_and_changed_lots_block():
    ledger = setup_case()
    for day in DAYS:
        assert not ledger.apply_at_open(day, {}, set())
    assert not ledger.pending and not ledger.completed
    ledger = setup_case()
    for d in DAYS[:4]:
        ledger.apply_at_open(d, {S: 1000}, set())
    with pytest.raises(UnsettledStockAction, match="unsettled at end"):
        ledger.verify(None)
    with pytest.raises(UnsettledStockAction, match="changed suspended holding"):
        ledger.apply_at_open(DAYS[4], {S: 800}, set())
    with pytest.raises(ValueError, match="skipped"):
        setup_case().apply_at_open(DAYS[1], {}, set())


def test_verify_rejects_frozen_value_errors_and_early_credit():
    ledger = setup_case()
    result = run(ledger)
    result.positions[1] = replace(result.positions[1], market_value=D(10001))
    with pytest.raises(ValueError, match="mark or position"):
        ledger.verify(result)
    result.equity_curve[2] = replace(result.equity_curve[2], cash=D("48.02"))
    with pytest.raises(ValueError, match="settlement mismatch"):
        ledger.verify(result)
    result.trades[0] = replace(result.trades[0], cash_after=D("48.02"))
    with pytest.raises(ValueError, match="buying power"):
        ledger.verify(result)


def test_anchor_compares_each_metric_and_handles_failed_accounts():
    actual = dict(total=D("0.0100"), trades=3, audit_sha256="hash", equity_sha256="equity")
    archive = {**actual, "total": "0.0100"}
    study.verify_anchor(actual, archive)
    for key in ("blocked", "total", "trades", "audit_sha256", "equity_sha256", "trades_sha256"):
        with pytest.raises(ValueError, match=key):
            study.verify_anchor(actual, {**archive, key: "drift"})
    with pytest.raises(ValueError, match="unknown settlement mode"):
        study.execute(None, None, None, None, None, None, None, "stress", "optimistic")
