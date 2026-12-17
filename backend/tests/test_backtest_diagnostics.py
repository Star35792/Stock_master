from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.repositories.backtest_diagnostics import Fill, Ledger
from app.services import backtest_diagnostics as costs
from app.services.return_attribution import attribution

A = "600000.SH"
B = "600519.SH"
T = date(2026, 11, 10)
U = T + timedelta(days=1)
V = U + timedelta(days=1)
ZERO = D(0)


@pytest.fixture
def sample():
    params = {
        "fee_model_version": "a_share_cost_v1",
        "commission_rate": "0.001",
        "min_commission": "0",
        "slippage_bps": "0",
        "transfer_fee_rate": "0",
        "sell_stamp_duty_rate": "0",
        "exchange_fee_rate": "0",
    }
    fills = [
        Fill(T, A, "buy", 10, D(10), D(10), D(".10"), D("899.9")),
        Fill(U, A, "sell", 5, D(12), D(12), D(".06"), D("959.84")),
        Fill(V, A, "sell", 5, D(14), D(14), D(".07"), D("1029.77")),
    ]
    positions = [(T, A, 10, D(11), D(110)), (U, A, 5, D(13), D(65))]
    equity = [
        (T, D("899.9"), D(110), D("1009.9")),
        (U, D("959.84"), D(65), D("1024.84")),
        (V, D("1029.77"), ZERO, D("1029.77")),
    ]
    ledger = Ledger(
        1, D(1000), D("1029.77"), D(".02977"), T, V, params, "v", "code", fills, equity, positions
    )
    bars = {
        (f.day, A): SimpleNamespace(
            open=f.reference,
            close=f.reference + 1,
            is_suspended=False,
            security_type="stock",
            amount=D(10000),
        )
        for f in fills
    }
    return ledger, bars


def test_cost_cash_and_daily_industry_reconcile_through_liquidation(sample):
    ledger, bars = sample
    costs.audit(ledger, bars)
    peers = [
        (T, A, "one", D(11)),
        (U, A, "two", D(13)),
        (V, A, "two", D(15)),
        (T, B, "one", D(14)),
        (U, B, "one", D(14)),
        (V, B, "one", D(14)),
    ]
    factors = {"f@1": {(T, A): (D(2), 1), (U, A): (D(3), 2)}}
    report = attribution(ledger, bars, peers, factors)
    assert abs(report["reconciliation_gap"]) < D("1e-20")
    assert abs(sum(report["return_contributions"].values()) - ledger.total_return) < D("1e-20")
    assert report["amounts"]["explicit_fees"] == D("-.23")
    assert report["amounts"]["timing"] == 0
    assert report["daily"][1]["prior_exposure"]["f@1"]["factor_run_ids"] == [1]
    assert report["daily"][1]["amounts"]["selection"] > 0
    assert abs(report["daily"][2]["amounts"]["selection"]) < D("1e-20")
    assert attribution(ledger, bars, [], {})["amounts"]["unattributed"] == 30
    comparison = costs.cost_scenarios(ledger, bars, D(".01"))
    assert comparison["linear_capacity"] == 1000
    assert comparison["scenarios"]["a_share_cost_v1"]["fixed_path_final"] == ledger.final
    assert comparison["scenarios"]["a_share_cost_v2"]["fees"] > D(".23")
    assert costs.impact_rate(ZERO) == 0
    assert comparison["groups"][0]["impact"] == D(".1")


def test_gross_impact_aggregates_both_sides_and_never_imputes_missing_amount(sample):
    ledger, bars = sample
    first = ledger.fills[0]
    both = replace(ledger, fills=[first, replace(first, side="sell")])
    stress = costs.cost_scenarios(both, bars, D(".01"))
    assert len(stress["groups"]) == 1
    assert stress["bottleneck"]["participation"] == D(".02")
    assert stress["bottleneck"]["exceeds_cap"]
    bars[T, A].amount = None
    incomplete = costs.cost_scenarios(ledger, bars, D(".01"))
    assert incomplete["status"] == "insufficient_evidence" and "linear_capacity" not in incomplete


def test_tampering_and_offsetting_daily_errors_block_output(sample):
    ledger, bars = sample
    for bad in (
        replace(ledger, positions=ledger.positions[:-1]),
        replace(ledger, fills=[replace(ledger.fills[0], fees=ZERO), *ledger.fills[1:]]),
        replace(ledger, final=D(1000)),
        replace(ledger, total_return=D(".5")),
        replace(ledger, fills=[replace(ledger.fills[0], cash_after=ZERO), *ledger.fills[1:]]),
    ):
        with pytest.raises(ValueError):
            costs.audit(bad, bars)
    changed = replace(ledger, equity=[(T, D("899.9"), D(110), D(1010)), *ledger.equity[1:]])
    with pytest.raises(ValueError, match="Daily attribution"):
        attribution(changed, bars, [], {})
    del bars[V, A]
    with pytest.raises(ValueError, match="Missing"):
        costs.audit(ledger, bars)


def test_snapshot_mismatch_blocks_before_ledger_analysis(sample):
    ledger, _ = sample
    with pytest.raises(ValueError, match="verified"):
        costs.verified_market(None, ledger)
