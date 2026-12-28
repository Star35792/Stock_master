from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from scripts.research import challenge_stock_fractional_fills as trial

CAUSE = trial.CAUSE + "300015.SZ on 2018-05-24"


def adjustments(mode):
    extra = D("3.02")
    actual = 3 if mode == "floor" else 4
    return [dict(
        symbol="300015.SZ", day=date(2018, 5, 24), held=100, ratio=D(".0302"),
        theoretical=extra, added=actual, difference=actual-extra, kind="estimated_shares",
        rounding=mode,
    )]


def rows():
    result = {mode: dict(mode=mode, dividend_tax=D(0), fees={}, adjustments=[])
              for mode in trial.MODES}
    result["strict"]["blocked"] = CAUSE
    for mode in trial.MODES[1:]:
        result[mode].update(adjustments=adjustments(mode), total=D("0.1"))
    return result


def test_reconcile_each_estimation_and_preserve_later_blocks():
    review = rows()
    review["ceil"].pop("total")
    review["ceil"]["blocked"] = "later rights issue"
    trial.validate_sensitivity(review)
    review["floor"]["adjustments"][0]["added"] = 4
    with pytest.raises(ValueError, match="unreconciled"):
        trial.validate_sensitivity(review)


def test_unaffected_account_must_be_identical_and_settings_must_not_move():
    review = rows()
    for row in review.values():
        row.pop("blocked", None)
        row.update(adjustments=[], total=D(0))
    trial.validate_sensitivity(review)
    review["floor"]["total"] = D(1)
    with pytest.raises(ValueError, match="unaffected"):
        trial.validate_sensitivity(review)
    review = rows()
    review["ceil"]["dividend_tax"] = D("0.1")
    with pytest.raises(ValueError, match="cost"):
        trial.validate_sensitivity(review)
    review = rows()
    review["floor"]["adjustments"].clear()
    with pytest.raises(ValueError, match="first fractional"):
        trial.validate_sensitivity(review)


def test_stress_only_changes_rounding_and_creates_a_fresh_ledger(monkeypatch):
    calls = []
    fees = dict.fromkeys(trial.ref.FEE_RATES, "2")
    base = NS(slippage=D("0.0002"), evidence={"events": []})

    def engine(
        con, config, signals, inputs, tax, *, use_plan_quantities, tradability_policy, stress,
    ):
        assert use_plan_quantities and tax == D(".2")
        assert config["slippage_bps"] == "10" and tradability_policy.slippage == D(".001")
        assert not tradability_policy.evidence["events"]
        tradability_policy.evidence["events"].append("one")
        calls.append(stress)
        if stress is not None:
            assert not stress.decline_rights and not stress.star_minimum and not stress.adjustments
            stress.adjustments.extend(adjustments(stress.fractional))
        raise trial.UnsettledStockAction(CAUSE if not stress else "second event")

    monkeypatch.setattr(trial.replay, "replay", engine)
    records = {
        mode: trial.replay_one(None, fees, [], None, base, "stress", mode) for mode in trial.MODES
    }
    trial.validate_sensitivity(records)
    assert calls[0] is None and calls[1] is not calls[2]
    assert records["strict"]["blocked"] == CAUSE
    assert records["ceil"]["blocked"] == "second event"
    assert not base.evidence["events"] and base.slippage == D(".0002")
    assert fees["slippage_bps"] == "2"
    with pytest.raises(ValueError, match="unexpected"):
        trial.replay_one(None, fees, [], None, base, "stored", "ceil")


def test_phase_pairs_selected_by_block_only_and_strict_replay_must_match():
    archive = [dict(offset=i, accounts={
        n: {c: {} for c in trial.COSTS} for n in trial.phases.NAMES
    }) for i in range(21)]
    archive[0]["accounts"]["plain"]["adjacent"]["blocked"] = "rights"
    archive[4]["accounts"]["plain"]["stress"]["blocked"] = CAUSE
    archive[20]["accounts"][trial.phases.NAMES[1]]["double"]["blocked"] = CAUSE
    assert trial.affected(archive) == [(archive[4], ["stress"]), (archive[20], ["double"])]
    with pytest.raises(ValueError, match="incomplete"):
        trial.affected(archive[1:])
    archive[4]["targets_sha256"] = {"plain": "same"}
    case = dict(targets_sha256={"plain": "same"}, accounts={"plain": {"stress": rows()}})
    trial.verify_phase(case, archive[4])
    case["accounts"]["plain"]["stress"]["strict"]["blocked"] = "different"
    with pytest.raises(ValueError, match="strict phase"):
        trial.verify_phase(case, archive[4])
    case["targets_sha256"] = {}
    with pytest.raises(ValueError, match="targets"):
        trial.verify_phase(case, archive[4])


def test_rounding_directions_must_start_from_identical_holdings():
    review = rows()
    review["floor"]["adjustments"][0].update(held=200, ratio=D(".0151"))
    with pytest.raises(ValueError, match="inconsistent pre-event"):
        trial.validate_sensitivity(review)
