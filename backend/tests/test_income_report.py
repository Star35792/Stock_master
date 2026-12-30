"""The study gate must not select on completed cohorts or the best review frequency."""

import json
import sys
from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal as D

import pytest

from scripts.research import income_report as report, income_study as study
from tests import test_compare_pure_stock as sample
from tests.test_income_study import _run


def _window(gain, passed):
    return dict(passed=passed, layers=[dict(delta={"total": gain}) for _ in range(4)])


def test_every_leave_one_out_floor_and_four_resets_are_required():
    periods = [_window(D(1), True) for _ in range(7)]
    periods[1] = _window(D(8), False)
    periods[2] = _window(D(-3), False)
    summary = report._stability(periods)
    assert summary["stable"] == [3, 4, 5, 6] and summary["passed"]
    assert summary["leave_one_out_floor"] == [D(".2")] * 4
    for loss in (D("-4"), None):
        periods[2]["layers"][3]["delta"]["total"] = loss
        assert not report._stability(periods)["passed"]
    periods[2] = _window(D(1), False)
    periods[3]["passed"] = False
    assert not report._stability(periods)["passed"]
    with pytest.raises(ValueError, match="six"):
        report._stability(periods[:-1])


def test_matching_two_costs_retains_interruption_and_worst_paired_drawdown(monkeypatch):
    name, ref = study.breadth.FULL, report.BASE
    result = sample._data(monkeypatch, (report.OLD, ref, name))
    sample._block(sample._pick(result, ref, 3))
    sample._block(sample._pick(result, name, 6, stress=True))
    sample._block(sample._pick(result, name, 9, stress=True))
    # The first loss is outside the strict intersection. The second is inside.
    sample._pick(result, name, 3)["drawdown"] = "-0.9"
    sample._pick(result, name, 12)["drawdown"] = "-0.21"
    periods = study.periods(result)
    grids = [report.compare._index(w, result["names"]) for w in periods]
    rows = []
    for w, grid in zip(periods, grids, strict=True):
        groups = {k: {} for k in grid}
        for r in w["accounts"]:
            key = r["name"], r["interval"], r["supplemental"], r["stress"]
            groups[key][r["offset"]] = r
        rows.append(groups)
    summary = report._compare(result, grids, rows, name, ref, 60)
    long = summary["continuous"]
    assert not summary["passed"] and summary["stable"] == list(range(1, 7))
    assert not long["completion_ok"] and len(long["common_triple"]) == 16
    assert [r["paired"] for r in long["layers"]] == [17, 17, 20, 20]
    assert long["layers"][0]["worst"] == D("-.21")
    assert long["layers"][0]["control_worst"] == D("-.2")
    assert set(long["layers"][0]["offsets"]) == set(range(0, 60, 3)) - {3, 6, 9}
    assert long["layers"][0]["delta"]["total"] == D(".1")


def test_derive_differences_before_aggregation_and_do_not_count_missing_sharpe():
    a, b = {}, {}
    for i, (x, y) in enumerate(((10, 5), (20, 2), (30, 40))):
        a[i] = dict.fromkeys(report.METRICS, str(x)) | {"name": study.breadth.FULL}
        b[i] = dict.fromkeys(report.METRICS, str(y)) | {"name": report.BASE}
    a[2]["sharpe"] = None
    left = {i: (report.compare.pairs._Success(D(x["total"]), D(), None), ()) for i, x in a.items()}
    right = {i: (report.compare.pairs._Success(D(x["total"]), D(), None), ()) for i, x in b.items()}
    layer = report.compare.paired._layer(left, right, list(a), False, False, ())
    ratios = {(False, False, i): (None if i == 2 else D(1), D(0)) for i in a}
    layer.update(report.compare.paired._sharpe(layer, ratios))
    for k in report.METRICS:
        layer.setdefault(f"median_{k}_delta", None)
    pairs = report._details(layer, a, b)
    assert pairs["delta"]["total"] == 5
    assert pairs["sharpe_paired"] == 2 and pairs["offsets"][2]["sharpe"] is None


@pytest.mark.parametrize("name", (study.HOLD, *study.BREADTH.arms))
def test_archive_attribution_reconciles_before_pairing(name):
    _, original, note = _run(name)
    row, note = study.encoded((original, note))
    report._validate_note(row, note)
    note["risk"]["mean_cash_weight"] = "1"
    with pytest.raises(ValueError, match="cash"):
        report._validate_note(row, note)
    note = study.encoded(_run(name)[2])
    next(iter(note["stocks"].values()))["net"] = "-1"
    with pytest.raises(ValueError, match="contributions"):
        report._validate_note(row, note)
    with pytest.raises(ValueError, match="interrupted"):
        report._validate_note({"blocked": "unsettled"}, note)


def test_control_and_clock_drift_reject_before_summarizing():
    group = dict(start="a", end="b", sessions=240, calendar_sha256="x")
    group["accounts"] = [asdict(x) for x in study.BREADTH.settings]
    paths = [[240, "a" * 64] for _ in study.BREADTH.settings]
    size = len(study.audit.study.settings(study.audit.CONTROL))
    baseline = deepcopy(group)
    baseline["accounts"] = baseline["accounts"][:size]
    previous = deepcopy(paths[:size])
    study._check_group(group, paths, baseline, previous)
    paths[-1][1] = "b" * 64
    with pytest.raises(ValueError, match="review clock"):
        study._check_group(group, paths, baseline, previous)
    paths[1][1] = "c" * 64
    with pytest.raises(ValueError, match="controls"):
        study._check_group(group, paths, baseline, previous)


def test_no_report_for_changed_policy_budget_or_promotion():
    for flag in ("automatic_promotion", "pit_verified"):
        with pytest.raises(ValueError, match="contract"):
            report.restore({"contract": study.contract() | {flag: True}})
    contract = study.contract()
    contract["budgets"][study.breadth.FULL]["seats"] = 4
    with pytest.raises(ValueError, match="contract"):
        report.restore({"contract": contract})


def test_read_only_command_distinguishes_packed_hash_and_body(monkeypatch, capsys):
    def load(stamp, digest, design):
        assert design is study.BREADTH
        assert (stamp, digest) == ("20261229-1610", "a" * 64)
        return "test"

    monkeypatch.setattr(study, "read", load)
    monkeypatch.setattr(
        report,
        "summarize",
        lambda _: dict(contract=study.contract(), body_sha256="b" * 64, decisions={}, levels=[]),
    )
    args = ["income_report", "--read", "20261229-1610", "a" * 64]
    monkeypatch.setattr(sys, "argv", args)
    report.main()
    output = json.loads(capsys.readouterr().out)
    assert output["packed_sha256"] == "a" * 64 and output["body_sha256"] == "b" * 64
    assert output["contract"]["research_only"] is True and "levels" not in output
    monkeypatch.setattr(sys, "argv", [*args, "--store", "20261229-1611"])
    with pytest.raises(SystemExit) as invalid:
        report.main()
    assert invalid.value.code == 2


def test_tables_keep_cost_order_missing_sharpe_and_common_triples(monkeypatch, capsys):
    layers = [
        dict(
            supplemental=extra,
            stress=stress,
            paired=15,
            sharpe_paired=15,
            delta=dict(total=D(i) / 100, drawdown=D("-.015"), sharpe=D(".056")),
        )
        for i, (extra, stress) in enumerate(report.compare.SCENARIOS, 1)
    ]
    layers[0]["sharpe_paired"] = 0
    layers[0]["delta"]["sharpe"] = None
    pair = dict(
        interval=60,
        name=study.breadth.FULL,
        reference=study.HOLD,
        continuous=dict(layers=layers[::-1], common_triple=[]),
        stable=[1, 3],
    )
    result = dict(
        decisions={study.breadth.FULL: False},
        body_sha256="b" * 64,
        levels=[[dict(interval=20)]],
        contrasts=[pair, dict(interval=20)],
    )
    monkeypatch.setattr(study, "read", lambda *_: {})
    monkeypatch.setattr(report, "summarize", lambda _: result)
    args = ["income_report", "--read", "20261229-1610", "a" * 64, "--tables"]
    monkeypatch.setattr(sys, "argv", args)
    report.main()
    text = capsys.readouterr().out
    assert "F 未通过" in text and "仅供诊断" in text and "a" * 64 in text and "b" * 64 in text
    # Redirected stdout on Chinese Windows may still default to the GBK code page.
    assert text.encode("gbk").decode("gbk") == text
    assert text.count("F - H") == 1 and "| 0 | 2 |" in text
    assert "15（夏普 0） / 1.00 / -1.50 / — | 15 / 2.00 / -1.50 / 0.056" in text
    monkeypatch.setattr(sys, "argv", [*args, "--detail"])
    with pytest.raises(SystemExit, match="2"):
        report.main()


def test_table_levels_separate_cash_counts_order_totals_and_worst_account():
    row = dict(
        name=study.HOLD,
        complete=18,
        median_total=D(".25"),
        median_cagr=D(".05"),
        median_drawdown=D("-.08"),
        median_sharpe=None,
        sharpe_count=0,
        worst_drawdown=D("-.17"),
        median_turnover=D(".66"),
        median_friction=D("70"),
        median_exposure=D(".61"),
        risk=dict(
            mean_count=8,
            mean_effective=D("6.1"),
            mean_cash_weight=D(".37"),
            peak_symbol_weight=D(".23"),
            peak_industry_weight=D(".44"),
        ),
        orders=146,
        trades=144,
        rejected=1,
        pending=1,
    )
    assert report.income_tables._levels(row) == (
        "H",
        18,
        "25.00",
        "5.00",
        "-8.00",
        "—",
        0,
        "-17.00",
        "0.66",
        "70.00",
    )
    assert report.income_tables._exposure(row) == (
        "H",
        "8.00",
        "6.10",
        "61.00",
        "37.00",
        "23.00",
        "44.00",
        "146 / 144 / 1 / 1",
    )


def test_tables_distinguish_tiny_changes_from_true_ties():
    display = report.income_tables._number
    assert display(D("-0.000400488"), places=3) == "-0.00040"
    assert display(D("0.0000352"), scale=100) == "0.0035"
    assert display(D("-0E-28"), places=3) == "0.000"
