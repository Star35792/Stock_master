"""Independent starts, blocked-path denominators and exact annual reconciliation."""

import json
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from itertools import product

import pytest

from scripts.research import compare_mixed_pairs as report
from scripts.research.mixed_cash_orders import TARIFFS

p = report.pairs
NAMES = ["old", "core", "core_limit"]


def _value(row, total, drawdown):
    with localcontext(prec=90):
        row.update(
            total=total, drawdown=drawdown, final=str((1+D(total))*50000),
            sharpe=None if not D(total) and not D(drawdown) else "0.5",
        )
    row["years"][0]["total"] = total


def _window(years, i):
    ds = date.fromisoformat(years[0][0])
    signals = {j: str(ds+timedelta(days=j)) for j in p.OFFSETS}
    periods = [(int(start[:4]), start, end, n) for start, end, n in years]
    w = dict(
        start=str(ds), end=years[-1][1], sessions=sum(v[-1] for v in years),
        calendar_sha256=str(i), accounts=[],
    )
    for name, interval, offset, extra, stress in product(
        NAMES, p.INTERVALS, p.OFFSETS, p.FLAGS, p.FLAGS,
    ):
        row = dict(
            name=name, interval=interval, offset=offset, supplemental=extra, stress=stress,
            first_signal=signals[offset], observations=w["sessions"], years=[
                dict(year=y, start=a, end=b, sessions=n, total="0") for y, a, b, n in periods
            ],
        )
        if name == "old":
            _value(row, "0.10", "-0.3")
        elif name == "core":
            _value(row, "0.20", "-0.2")
        else:
            _value(row, "0.30", "-0.1")
        w["accounts"].append(row)
    clock = [w["start"], w["end"], w["sessions"], str(i), list(signals.values()), periods]
    return w, clock


@pytest.fixture
def result(monkeypatch):
    rows = [_window(years, i) for i, years in enumerate(report.YEARS)]
    monkeypatch.setattr(report, "CLOCK", report._digest([clock for _, clock in rows]))
    return dict(
        names=NAMES.copy(), intervals=list(p.INTERVALS), offsets=list(p.OFFSETS),
        metrics=report.metrics.VERSION, pairs_version=p.VERSION, version="test", plan="test",
        capital="50000", research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False, automatic_promotion=False,
        data=dict(common_calendar="0"), costs=[t.contract() for t in TARIFFS],
        continuous=rows[0][0], windows=[w for w, _ in rows[1:]],
    )


def _pick(data, offset, *, name="core", interval=60, extra=False, stress=False):
    return next(row for row in data["continuous"]["accounts"] if (
        row["name"], row["interval"], row["offset"], row["supplemental"], row["stress"]
    ) == (name, interval, offset, extra, stress))


def _block(row):
    for key in ("total", "drawdown", "sharpe", "final", "years", "observations"):
        del row[key]
    row.update(blocked="missing settlement", completed_closes=100)


def test_report_never_changes_input_or_promotes_results(result):
    original = deepcopy(result)
    answer = report.compare(result, "core_limit", "core")
    assert result == original and not answer["automatic_promotion"]
    assert answer["planned"] == 20 and answer["required_double"] == 11
    assert len(answer["windows"]) == 6 and answer["continuous"]["common_double"] == 20
    for i, period in enumerate([answer["continuous"], *answer["windows"]]):
        assert period["window"] == i
        assert len(period["common_four"]) == len(period["by_settlement"]) == 4
        for a in period["common_four"]:
            assert a["meets_thresholds"] and a["offsets"] == list(p.OFFSETS)
            assert a["median_total_delta"] == a["median_drawdown_delta"] == D("0.1")
            assert a["baseline_median_total"] == D("0.2")
            assert ("years" in a) is (i == 0)
    result["continuous"]["accounts"].reverse()
    for w in result["windows"]:
        w["accounts"].reverse()
    assert report.compare(json.loads(json.dumps(result)), "core_limit", "core") == answer


def test_joint_intersection_uses_all_eight_accounts_by_actual_start(result):
    _block(_pick(result, 0, name="old"))
    _block(_pick(result, 3, stress=True))
    _block(_pick(result, 6, extra=True))
    _block(_pick(result, 9, name="old", extra=True, stress=True))
    _block(_pick(result, 12, interval=20))
    _value(_pick(result, 6), "0.99", "-0.98")
    _value(_pick(result, 15, stress=True), "0.1", "-0.2")
    _value(_pick(result, 18, extra=True), "0.2", "-0.3")
    r = report.compare(result, "core", "old")["continuous"]
    assert [x["paired"] for x in r["by_settlement"]] == [18]*4
    assert [x["paired"] for x in r["common_four"]] == [16]*4
    assert r["common_offsets"] == list(range(12, 60, 3))
    assert r["common_double_offsets"] == [12, *range(21, 60, 3)]
    assert r["common_double"] == 14
    assert [x["double"] for x in r["common_four"]] == [16, 15, 15, 16]
    assert not r["by_settlement"][0]["tail_ok"] and r["common_four"][0]["tail_ok"]
    assert r["common_four"][0]["worst_drawdown"] == D("-0.2")
    assert r["by_settlement"][0]["worst_drawdown"] == D("-0.98")
    assert [x["candidate"] for x in r["blocked"]] == [0, 1, 1, 0]
    assert [x["baseline"] for x in r["blocked"]] == [1, 0, 0, 1]


@pytest.mark.parametrize("k", [0, 10, 11, 20])
def test_prespecified_threshold_uses_twenty_not_survivors(result, k):
    for i in p.OFFSETS[k:]:
        _block(_pick(result, i, extra=True))
    out = report.compare(result, "core", "old")
    row = out["continuous"]["common_four"][0]
    assert row["double"] == row["paired"] == k
    assert row["meets_thresholds"] is (k >= 11)
    assert out["continuous"]["by_settlement"][0]["double"] == 20
    assert all(w["common_double"] == 20 for w in out["windows"])
    if not k:
        assert row["tail_ok"] is None and row["median_total_delta"] is None
        assert all(y["median_total_delta"] is None for y in row["years"])


def test_signed_drawdown_tail_and_paired_medians_can_disagree(result):
    for i, x, y in zip(p.OFFSETS, ["0.20"]*11+["0.8"]*9, ["0.1"]*9+["0.7"]*11, strict=True):
        _value(_pick(result, i), x, "-0.4" if i == 0 else "-0.2")
        _value(_pick(result, i, name="old"), y, "-0.3")
    r = report.compare(result, "core", "old")["continuous"]["common_four"][0]
    assert r["median_total"] - r["baseline_median_total"] == D("-0.5")
    assert r["median_total_delta"] == D("0.1") and r["double"] == 17
    assert r["at_least_11"] and not r["tail_ok"] and not r["meets_thresholds"]


def test_years_use_the_same_joint_offsets_and_allow_rounded_ratios(result):
    _block(_pick(result, 0, stress=True, extra=True))
    for i in p.OFFSETS[1:]:
        row = _pick(result, i)
        _value(row, "0.2", "-0.2")
        row["years"][0]["total"] = "0.1"
        row["years"][1]["total"] = "0.090909090909090909090909091"
    r = report.compare(result, "core", "old")["continuous"]["common_four"][0]
    y, z, *_ = r["years"]
    assert y["year"] == 2021 and y["median_total_delta"] == 0 and y["better_total"] == 0
    assert z["year"] == 2022 and z["better_total"] == 19 and "drawdown" not in z
    assert z["median_total_delta"] == D("0.090909090909090909090909091")


def test_improvement_at_last_decimal_and_actual_twenty_day_offset(result):
    for i in p.OFFSETS:
        row = _pick(result, i, interval=20)
        _value(row, "0.1000000000000000000000000001", "-0.2999999999999999999999999999")
    with localcontext(prec=4):
        x = report.compare(result, "core", "old", 20)["continuous"]["common_four"][0]
    assert x["median_total_delta"] == x["median_drawdown_delta"] == D("1e-28")
    assert x["meets_thresholds"] and x["double_offsets"][-1] == 57


@pytest.mark.parametrize("bad", [
    "duplicate", "missing", "calendar", "shared_start", "one_start", "fee", "annual",
    "compound", "negative", "observations", "cash", "promote", "partial", "offset", "flags",
])
def test_invalid_data_rejected_even_outside_chosen_pair(result, bad):
    records = result["windows"][-1]["accounts"]
    row = records[-1]
    if bad == "duplicate":
        records[-1] = records[0]
    elif bad == "missing":
        result["windows"].pop()
    elif bad == "calendar":
        result["windows"][-1]["calendar_sha256"] = "other"
    elif bad == "shared_start":
        for r in records:
            r["first_signal"] = "2025-12-30"
    elif bad == "one_start":
        row["first_signal"] = "2025-12-30"
    elif bad == "fee":
        result["costs"][1]["impact_bps"] = "10"
    elif bad == "annual":
        row["years"][0]["sessions"] = 0
    elif bad == "compound":
        row["years"][0]["total"] = "0.29999999"
    elif bad == "negative":
        row["years"][1]["total"] = "-1"
    elif bad == "observations":
        row["observations"] -= 1
    elif bad == "cash":
        row["final"] = "50000"
    elif bad == "promote":
        result["automatic_promotion"] = True
    elif bad == "partial":
        _block(row)
        row["years"] = []
    elif bad == "offset":
        result["offsets"][0] = False
    else:
        row["supplemental"] = 1
    with pytest.raises(ValueError):
        report.compare(result, "core", "old")


def _raise_sharpe(result, rate="0.8"):
    for window in [result["continuous"], *result["windows"]]:
        for row in window["accounts"]:
            if row["name"] == "core" and row["interval"] == 60:
                row["sharpe"] = rate


def test_three_goals_add_sharpe_without_changing_older_reports(result):
    _raise_sharpe(result)
    saved = deepcopy(result)
    out = report.objectives(result, "core", "old")
    assert saved == result and out["research_only"] and not out["automatic_promotion"]
    assert out["required_triple"] == 11 and out["version"] == report.OBJECTIVES_VERSION
    assert "meets_three" not in report.compare(result, "core", "old")["continuous"]
    for w in [out["continuous"], *out["windows"]]:
        assert w["meets_three"] and w["common_triple_offsets"] == list(p.OFFSETS)
        for layer in w["by_settlement"]+w["common_four"]:
            assert layer["meets_three"] and layer["median_sharpe_delta"] == D("0.3")
    short = report.objectives(result, "core", "old", 20)["continuous"]
    assert short["common_double"] == 20 and short["common_triple"] == 0
    assert not short["meets_three"]


def test_sharpe_overlap_and_threshold_use_actual_start(result):
    _raise_sharpe(result)
    for j, i in enumerate(p.OFFSETS[:9]):
        _pick(result, i, stress=bool(j % 2), extra=j > 3)["sharpe"] = "0.50"
    assert report.objectives(result, "core", "old")["continuous"]["meets_three"]
    _pick(result, 27, stress=True, extra=True)["sharpe"] = "-0.1"
    bad = report.objectives(result, "core", "old")["continuous"]
    assert all(x["meets_three"] for x in bad["by_settlement"])
    assert bad["common_triple"] == 10 and not bad["meets_three"]
    assert bad["common_triple_offsets"] == list(p.OFFSETS[10:])


def test_undefined_sharpe_block_and_tail_remain_visible(result):
    _raise_sharpe(result)
    _block(_pick(result, 3, stress=True))
    _value(_pick(result, 6, name="old"), "0", "0")
    tail = _pick(result, 9)
    _value(tail, "0.3", "-0.31")
    tail["sharpe"] = "1"
    result["continuous"]["accounts"].reverse()
    w = report.objectives(result, "core", "old")["continuous"]
    a, b, c, _ = w["by_settlement"]
    assert a["paired"] == b["paired"] == 19 and c["paired"] == 20
    assert a["sharpe_paired"] == 18 and b["sharpe_paired"] == 19
    assert a["median_sharpe_delta"] == D("0.3") and a["triple"] == 17
    assert w["common_triple"] == 17 and not a["tail_ok"] and not w["meets_three"]


def test_triple_diff_is_paired_exact_and_includes_nonwinners(result):
    with localcontext(prec=6):
        for j, i in enumerate(p.OFFSETS):
            a, b = _pick(result, i), _pick(result, i, name="old")
            a["sharpe"], b["sharpe"] = (
                ("2", "4") if j < 6 else ("5", "0") if j < 12
                else ("1.000000000000000000000000001", "1")
            )
        layer = report.objectives(result, "core", "old")["continuous"]["by_settlement"][0]
    assert layer["median_sharpe"]-layer["baseline_median_sharpe"] == 1
    assert layer["median_sharpe_delta"] == D("1e-27")
    assert layer["better_sharpe"] == layer["triple"] == 14


def test_undefined_or_absent_pairs_cannot_pass(result):
    for i in p.OFFSETS:
        _value(_pick(result, i), "0", "0")
        _block(_pick(result, i, extra=True))
    w = report.objectives(result, "core", "old")["continuous"]
    a, _, c, _ = w["by_settlement"]
    assert a["paired"] == 20 and c["paired"] == 0
    for layer in (a, c):
        assert layer["median_sharpe_delta"] is None and layer["triple"] == 0
    assert not w["meets_three"]


def test_personal_tariff_requires_explicit_contract_selection_and_digest(result):
    from scripts.research.mixed_cash_orders import HUAXIN

    with pytest.raises(ValueError, match="tariff"):
        report.compare(result, "core", "old", schedule="unknown")
    with pytest.raises(ValueError, match="costs"):
        report.objectives(result, "core", "old", schedule="huaxin")
    result["costs"] = [t.contract() for t in HUAXIN]
    with pytest.raises(ValueError, match="costs"):
        report.objectives(result, "core", "old", schedule="huaxin")
    result["rules"] = {"tariff": "huaxin"}
    with pytest.raises(ValueError, match="costs"):
        report.compare(result, "core", "old")
    out = report.objectives(result, "core", "old", schedule="huaxin")
    assert out["fees_sha256"] == report.PERSONAL_FEES and out["tariff"] == "huaxin"
    result["costs"][1]["domestic_equity_etf"]["minimum"] = "1"
    with pytest.raises(ValueError, match="costs"):
        report.objectives(result, "core", "old", schedule="huaxin")
