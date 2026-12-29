"""Synthetic archives only, including strict interruptions and the separate rights scenario."""

from copy import deepcopy
from decimal import Decimal as D, localcontext

import pytest

from scripts.research import pure_stock_diagnostics as diag, replay_disclosed_stock as study
from tests.test_compare_pure_stock import (
    BASE,
    EXITS,
    _block,
    _data,
    _path,
    _pick,
    digest,
)
from tests.test_pure_stock_journal import S, _launch

report = diag.report
OFFSETS = report.pairs.OFFSETS
ARM, PEER = "exit_break", "exit_hold"


def _archive(monkeypatch, *, disclosed=False, declined=False):
    names = study.CONTROL if disclosed else ("old", BASE, *EXITS)
    data = _data(monkeypatch, names)
    for window in (data["continuous"], *data["windows"]):
        if disclosed:
            seed = [row for row in window["accounts"] if row["name"] == "exit_daily"]
            window["accounts"].extend(dict(row, name=k) for k in study.d.NAMES for row in seed)
        for row in window["accounts"]:
            row["equity_sha256"] = digest(row["offset"] // 9)
    if disclosed:
        flags = dict(
            research_only=True, ex_post=True, automatic_promotion=False, pit_verified=False,
        )
        panel = dict(
            version=report.selection.VERSION, watch_version=report.selection.WATCH_VERSION,
            sessions=1440, calendar=digest(0),
        )
        base = study.base.rules(panel, dict.fromkeys(study.base.CONTROL, digest(1)))
        proof = dict(
            **flags, calendar=digest(0), version=study.SOURCE, sessions=1440,
            ordinary_complete=dict(value=5, income=1), observations_sha256=digest(2),
            industry_control=study.industry_evidence([(day, (), ()) for day in range(1440)]),
            documents_sha256=digest(3),
        )
        receipts = dict(
            **flags, scope_sha256=digest(4), receipts_sha256=digest(5), values_sha256=digest(6),
        )
        data.update(
            version=study.SOURCE, plan=study.PLAN, names=list(study.NAMES),
            rules=study.rules(base, proof, receipts),
            base_original_sha256=digest(7), personal_checks=dict.fromkeys(study.CONTROL, digest(8)),
        )
    if declined:
        data["non_subscription"] = dict(
            version=report.rights.VERSION, source_sha256=digest(0), rows_sha256=digest(1),
            affected=3, completed=1,
        )
        _pick(data, BASE, 0)["declined"] = 2
        _pick(data, BASE, 0, extra=True)["declined"] = 1
    return data


@pytest.mark.parametrize("disclosed", [True, False])
@pytest.mark.parametrize("declined", [True, False])
def test_offline_archive_keeps_original_paired_gate_and_separates_derived_rights(
    monkeypatch, disclosed, declined,
):
    result = _archive(monkeypatch, disclosed=disclosed, declined=declined)
    name = study.d.PRIMARY if disclosed else ARM
    before = digest(result)
    with localcontext(prec=4):
        view = diag.diagnose(result, name, BASE)
    assert digest(result) == before
    assert view["non_subscription"] == result.get("non_subscription")
    assert view["name"] == name and view["baselines"] == [BASE]
    assert view["source_version"] == result["version"] and view["interval"] == 60
    assert view["research_only"] and view["ex_post"] and not view["pit_verified"]
    assert not view["automatic_promotion"] and view["planned"] == 20
    expected = report.paired.objectives(result, name, BASE, 60, schedule="huaxin")
    assert len(view["windows"]) == 6
    for i, (period, old) in enumerate(zip(
        [view["continuous"], *view["windows"]],
        [expected["continuous"], *expected["windows"]], strict=True,
    )):
        pair = period["comparisons"][BASE]
        assert pair["meets_three"] is old["meets_three"] is True
        assert period["joint"]["common_triple"] == old["common_triple"] == 20
        assert period["joint"]["common_triple_offsets"] == old["common_triple_offsets"]
        for current, ref in zip(pair["by_settlement"], old["by_settlement"], strict=True):
            assert {k: current[k] for k in ref} == ref
            assert ("leave_one_year_out" in current) == (i == 0)
    group = view["continuous"]["groups"][name][0]
    assert group["complete"] == 20 and group["unique_equity_paths"] == 7
    assert group["unique_executions"] == group["unique_holdings"] == 1
    if declined:
        view["non_subscription"]["affected"] = 99
        assert result["non_subscription"]["affected"] == 3


def test_common_triples_are_intersected_by_actual_offset_not_minimum_winner_count(monkeypatch):
    data = _archive(monkeypatch)
    for i, offset in enumerate(OFFSETS):
        _path(_pick(data, PEER, offset, stress=True), "0.10", "-0.2", "0.6")
        for extra, stress in ((False, False), (True, False), (True, True)):
            _path(_pick(data, PEER, offset, extra=extra, stress=stress), "0.10", "-0.2", "0.6")
        if i < 7:
            _path(_pick(data, BASE, offset, stress=True), "0.3", "-0.2", "0.6")
        if 7 <= i < 14:
            _path(_pick(data, PEER, offset, extra=True), "0.3", "-0.2", "0.6")
    view = diag.diagnose(data, ARM, (BASE, PEER))["continuous"]
    assert all(p["meets_three"] and p["common_triple"] == 13 for p in view["comparisons"].values())
    joint = view["joint"]
    assert joint["common_paired"] == joint["common_sharpe_paired"] == 20
    assert joint["common_triple"] == 6 and joint["common_triple_offsets"] == list(OFFSETS[14:])
    assert [layer["triple"] for layer in joint["by_settlement"]] == [20, 13, 13, 20]
    assert "meets_three" not in joint


def test_blocked_mismatched_fees_missing_sharpe_and_fully_unpaired_accounts(monkeypatch):
    result = _archive(monkeypatch)
    _block(_pick(result, BASE, 0, stress=True))
    _block(_pick(result, PEER, 3, extra=True))
    _path(_pick(result, ARM, 6, extra=True, stress=True), "0", "0", None)
    view = diag.diagnose(result, ARM, (BASE, PEER))["continuous"]
    assert view["joint"]["common_offsets"] == list(OFFSETS[2:])
    assert view["joint"]["common_sharpe_offsets"] == list(OFFSETS[3:])
    assert view["groups"][BASE][0]["complete"] == 20
    assert view["groups"][BASE][1]["blocked_reasons"] == {"unsettled action": 1}
    assert view["comparisons"][BASE]["by_settlement"][0]["paired"] == 19
    assert view["comparisons"][BASE]["by_settlement"][2]["paired"] == 20
    for i in OFFSETS:
        _block(_pick(result, ARM, i))
    view = diag.diagnose(result, ARM)["continuous"]
    assert view["joint"]["common_paired"] == 0
    assert view["comparisons"][BASE]["insufficient"]
    assert view["groups"][ARM][0]["unique_code_sets"] is None
    layer = view["comparisons"][BASE]["by_settlement"][0]
    for key in ("worst_drawdown_offset", "worst_total_delta", "worst_sharpe_delta_offset",
                "median_pre_friction_tax_net_delta", "median_exposure_delta"):
        assert layer[key] is None
    assert all(y["median_total_delta"] is None for y in layer["leave_one_year_out"])


def test_annual_deletion_uses_realized_compound_factors_and_keeps_tax_outstanding(monkeypatch):
    data = _archive(monkeypatch)
    for offset in OFFSETS:
        row = _pick(data, ARM, offset)
        _path(row, "0.32", "-0.1", "0.8")
        row["years"][0]["total"], row["years"][1]["total"] = "0.2", "0.1"
        row.update(
            fees=dict(row["fees"], commission="6"), friction="14.50",
            tax="3.80", pending_tax="200", exposure="0.45", stock_exposure="0.45",
            annual_vol="0.11", downside_vol="0.07",
        )
        _pick(data, BASE, offset).update(annual_vol="0.10", downside_vol="0.05")
    first = diag.diagnose(data, ARM)["continuous"]["comparisons"][BASE]["by_settlement"][0]
    assert first["median_total_delta"] == D(".22")
    assert first["median_exposure_delta"] == D("-.15")
    assert first["median_net_delta"] == D(11000)
    assert first["median_pre_friction_tax_net_delta"] == D(11005)
    assert first["median_pre_friction_tax_total_delta"] == D("0.22010")
    assert first["median_annual_vol_delta"] == D(".01")
    assert first["median_downside_vol_delta"] == D(".02")
    assert first["paired_sums"] == dict(
        net_delta=D(220000), price_and_shares_delta=D(220100), gross_dividend_delta=D(0),
        friction_saved=D(-80), dividend_tax_saved=D(-20),
    )
    assert [v["median_total_delta"] for v in first["leave_one_year_out"]] == [
        D("0.1"), D("0.1"), D(".22"), D(".22"), D(".22"), D(".22"),
    ]
    assert [v["omitted_year"] for v in first["leave_one_year_out"]] == list(range(2021, 2027))


def test_worst_pair_is_not_the_gap_of_independently_worst_accounts(monkeypatch):
    data = _archive(monkeypatch)
    _path(_pick(data, ARM, 3), "-0.30", "-0.45", "-1.1")
    _path(_pick(data, BASE, 6), "-0.40", "-0.6", "-1")
    first = diag.diagnose(data, ARM)["continuous"]["comparisons"][BASE]["by_settlement"][0]
    assert first["tail_ok"] and first["worst_drawdown_offset"] == 3
    assert first["baseline_worst_drawdown_offset"] == 6
    assert first["drawdown_delta_at_worst"] == first["worst_drawdown_delta"] == D("-.25")
    assert first["drawdown_delta_at_baseline_worst"] == D(".5")
    assert first["worst_total_delta"] == D("-.40")
    assert first["worst_sharpe_delta"] == D("-1.7")


def test_terminal_codes_use_only_fills_trace_and_confirmed_empty_hashes():
    held, _ = _launch(when=23)
    exited, _ = _launch()
    untraced = deepcopy(held)
    del untraced["trace"]
    unknown = dict(untraced)
    del unknown["journal"]
    assert diag._codes(unknown) is None and diag._codes(held) == (S,)
    assert diag._codes(exited) == ()
    other_size = dict(unknown, trace={"holdings": {S: [100, "10"]}})
    other_size["holdings_sha256"] = report.costs.holdings_sha256({S: 100})
    paths = diag._paths({0: exited, 3: held, 6: untraced, 9: unknown, 12: other_size}, False, False)
    assert paths["code_sets_known"] == 4 and paths["unknown_code_offsets"] == [9]
    assert paths["unique_code_sets"] == 2 and paths["unique_holdings"] == 3
    assert paths["symbol_accounts"] == {S: 3}
    assert paths["median_shared_symbols"] == D(".5")
    assert paths["bought_never_sold"] == 2 and paths["bought"] == 3
    assert paths["terminal_sets"] == [
        {"symbols": [], "offsets": [0]}, {"symbols": [S], "offsets": [3, 6, 12]},
    ]
    other_size["trace"]["holdings"].clear()
    with pytest.raises(ValueError, match="trace"):
        diag._codes(other_size)
    untraced["journal"]["entries"][0][3] *= 2
    with pytest.raises(ValueError, match="execution path"):
        diag._codes(untraced)


def test_invalid_incomplete_or_wrong_scenario_evidence_is_never_accepted(monkeypatch):
    data = _archive(monkeypatch)
    for other in ([BASE, BASE], [], [ARM], "unknown", None):
        with pytest.raises(ValueError):
            diag.diagnose(data, ARM, other)
    with pytest.raises(ValueError):
        diag.diagnose(data, ARM, interval=30)
    _pick(data, ARM, 0)["declined"] = 1
    with pytest.raises(ValueError, match="rights scenario"):
        diag.diagnose(data, ARM)
    _pick(data, ARM, 0)["declined"] = 0
    _pick(data, ARM, 0)["equity_sha256"] = "bad"
    with pytest.raises(ValueError, match="equity path"):
        diag.diagnose(data, ARM)
    data["windows"][2]["accounts"].pop()
    with pytest.raises(ValueError, match="grid"):
        diag.diagnose(data, ARM)
