"""Synthetic, closed accounts for the original and derived pure-stock reports."""

import json
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from itertools import product

import pytest

from scripts.research import (
    compare_pure_stock as report,
    report_pure_stock as archives,
)

paired, pairs, digest = report.paired, report.pairs, report.paired._digest
BASE = report.BASE
EXITS = ("exit_break", "exit_hold", "exit_thesis")


def _path(row, total, fall, sharpe):
    row["years"] = [d.copy() for d in row["years"]]
    row["years"][0]["total"] = total
    gross = 1+D(total)
    row.update(
        total=total, drawdown=fall, sharpe=sharpe,
        final=str(50000*gross), stock_pnl=str(50000*D(total)),
        cagr=str(gross**(D("365.25")/row["calendar_days"])-1),
    )


def _data(monkeypatch, names):
    digest_empty = digest([])
    windows, clocks = [], []
    for w, spans in enumerate(paired.YEARS):
        first = date.fromisoformat(spans[0][0])
        end = spans[-1][1]
        elapsed = (date.fromisoformat(end)-first).days
        signals = {i: str(first+timedelta(days=i)) for i in pairs.OFFSETS}
        periods = [(int(a[:4]), a, b, n) for a, b, n in spans]
        n = sum(p[-1] for p in periods)
        rows = []
        for name in names:
            fees = dict.fromkeys(report.account.FEES, "0")
            fees.update(commission="2", impact="8.50")
            template = dict(
                observations=n, calendar_days=elapsed, years=[
                    dict(year=y, start=a, end=b, sessions=k, total="0") for y, a, b, k in periods
                ],
                name=name, pending=0, stock_exposure="0.6", exposure="0.6",
                fund_exposure="0", fund_pnl="0", fund_paid="0",
                tax="2.80", pending_tax="1.60", stock_gross="21", trades=2,
                audit=dict(stock_trades=2, orders=3), turnover="0.9", friction="10.50", fees=fees,
                execution_sha256=digest([name]), holdings_sha256=digest_empty,
            )
            if name in ("old", BASE):
                _path(template, "0.10" if name == BASE else "0.30", "-0.2", "0.6")
            else:
                _path(template, "0.2", "-0.1", "0.8")
            if name == "exit_break":
                template["audit"].update(exit_signals=2, exit_orders=1, exit_fills=1)
            for f, o, x, s in product(pairs.INTERVALS, pairs.OFFSETS, pairs.FLAGS, pairs.FLAGS):
                rows.append(dict(
                    **template, interval=f, offset=o, supplemental=x, stress=s,
                    first_signal=signals[o],
                ))
        windows.append(dict(
            start=str(first), end=end, sessions=n, calendar_sha256=digest(w), accounts=rows,
        ))
        clocks.append([str(first), end, n, digest(w), list(signals.values()), periods])
    monkeypatch.setattr(paired, "CLOCK", digest(clocks))
    data = dict(common_calendar=digest(0))
    monkeypatch.setattr(report.panel, "INPUT_SHA", digest(data))
    return dict(
        version=report.SOURCE, plan=report.PLAN, names=list(names), data=data,
        issuer=dict(sha256=report.replay.PRICE_PROOF), offsets=list(pairs.OFFSETS),
        intervals=list(pairs.INTERVALS), capital="50000", book_version=report.account.VERSION,
        fill_version=report.orders.VERSION, pairs_version=pairs.VERSION,
        metrics=paired.metrics.VERSION, costs=[m.contract() for m in report.orders.HUAXIN],
        automatic_promotion=False, **report.rights.FLAGS,
        rules=dict(
            tariff="huaxin", baseline=BASE, primary="floor" if "floor" in names else "exit_break",
            interval=60, plan=report.PLAN, panel=dict(version=report.selection.VERSION),
            panel_sha256=digest(dict(version=report.selection.VERSION)),
            positions=report.positions.VERSION, signals=report.signals.VERSION,
            signal_plan=report.signals.PLAN, signal_primary="exit_thesis",
            reinvestment_plan=report.signals.REINVESTMENT,
            exits={k: report.signals.contract()[k] for k in names if k.startswith("exit_")},
        ),
        continuous=windows[0], windows=windows[1:],
    )


@pytest.fixture
def signals(monkeypatch):
    return _data(monkeypatch, ("old", BASE, *EXITS))


def _pick(result, name, offset, *, stress=False, extra=False):
    return next(r for r in result["continuous"]["accounts"] if (
        r["name"], r["interval"], r["offset"], r["supplemental"], r["stress"]
    ) == (name, 60, offset, extra, stress))


def _block(row):
    for k in list(row):
        if k not in report.rights.KEYS:
            del row[k]
    row.update(blocked="unsettled action", completed_closes=70)


def test_offline_report_preserves_intersections_and_six_independent_windows(monkeypatch, signals):
    _block(_pick(signals, BASE, 3))
    _block(_pick(signals, "exit_break", 6, stress=True))
    monkeypatch.setattr(archives, "_open", lambda *args: signals)
    result = archives.build("stock", name="exit_break", baseline=BASE)
    assert result["research_only"] and not result["automatic_promotion"]
    assert not result["pit_verified"] and result["sidecar_body"] is None
    group, = result["comparisons"]
    assert group["common"] == 18 and len(group["resets"]) == 6
    # Each settlement uses the same intersection for both impact levels.
    assert [s["paired"] for s in group["settings"]] == [18, 18, 20, 20]
    strict = group["settings"][0]
    assert strict["delta"]["total"] == D("0.1") and strict["changed_holdings"] == 0
    assert strict["exits"] == [36, 18, 18]
    with pytest.raises(ValueError, match="unplanned"):
        list(archives.paired({}, True))
    with pytest.raises(ValueError, match="no preregistered"):
        archives.build("stock", name="")


def test_offline_rejects_unknown_receipt_or_changed_body(monkeypatch):
    for study, flag in [("../stock", False), ("stock", 1)]:
        with pytest.raises(ValueError, match="unknown"):
            archives.restore(study, non_subscription=flag)
    monkeypatch.setattr(archives.replay.archives, "_open", lambda *args: {"changed": True})
    with pytest.raises(ValueError, match="noncanonical"):
        archives.restore("stock")


def test_full_matrix_is_recomputed_on_the_predeclared_pairs(monkeypatch):
    data = _data(monkeypatch, (*report.POLICIES, *EXITS))
    data["continuous"]["pairs"] = [dict(median_total_delta="99")]
    _block(_pick(data, "old", 0))
    _block(_pick(data, BASE, 3))
    _block(_pick(data, "floor", 6, stress=True))
    before = digest(data)
    with localcontext(prec=5):
        summary = report.summarize(data)
    assert digest(data) == before
    assert summary["research_only"] and not summary["automatic_promotion"]
    assert summary["non_subscription"] is None
    assert json.dumps(summary, default=str, allow_nan=False)
    comparisons = summary["comparisons"]
    assert set(comparisons["floor_retain8"]) == {BASE, "floor", "retain8"}
    assert set(comparisons["jump_half"]) == {BASE, "uniform"}
    assert set(comparisons["exit_break"]) == {BASE, "exit_hold"}
    assert comparisons[BASE]["old"]["60"]["continuous"]["by_settlement"][0][
        "median_total_delta"
    ] == D("-.20")
    run = comparisons["floor"][BASE]["60"]
    assert len(run["windows"]) == 6
    assert run["continuous"]["common_triple"] == 18
    assert run["continuous"]["meets_three"]
    assert [x["paired"] for x in run["continuous"]["by_settlement"]] == [18, 18, 20, 20]
    strict = run["continuous"]["by_settlement"][0]
    assert strict["median_total_delta"] == D(".1")
    assert strict["median_sharpe_delta"] == D(".2")
    assert strict["median_cagr_delta"] > 0
    assert strict["median_net_delta"] == 5000
    assert strict["changed_executions"] == 18 and strict["changed_trade_counts"] == 0
    assert strict["changed_holdings"] == 0
    own = summary["groups"]["floor"]["60"]["continuous"]
    assert own[0]["complete"] == 20 and own[1]["complete"] == 19
    assert own[1]["blocked_reasons"] == {"unsettled action": 1}
    assert own[0]["median_unfilled"] == 1 and own[0]["median_tax"] == D("2.8")
    assert summary["groups"]["exit_break"]["20"]["windows"][0][0]["sum_exit_fills"] == 20


def test_rights_remain_separate_and_midpoints_use_paired_deltas(signals):
    signals["non_subscription"] = dict(
        version=report.rights.VERSION, source_sha256=digest(0), rows_sha256=digest(1),
        affected=2, completed=1,
    )
    _pick(signals, BASE, 0)["declined"] = 2
    _pick(signals, BASE, 0, extra=True)["declined"] = 1
    for i, offset in enumerate(pairs.OFFSETS):
        a = _pick(signals, "exit_break", offset)
        b = _pick(signals, BASE, offset)
        if i >= 11:
            _block(_pick(signals, BASE, offset, stress=True))
        elif not i:
            _path(a, "0", "0", None)
        else:
            a.update(exposure="0.4", stock_exposure="0.4")
            v = "0.1" if i <= 5 else "0.9"
            b.update(exposure=v, stock_exposure=v)
    summary = report.summarize(signals)
    assert summary["non_subscription"] == signals["non_subscription"]
    trial = summary["comparisons"]["exit_break"][BASE]["60"]["continuous"]
    assert trial["insufficient"] and not trial["meets_three"]
    layer = trial["by_settlement"][0]
    assert layer["paired"] == 11 and layer["sharpe_paired"] == 10
    assert layer["median_exposure_delta"] == 0
    assert layer["median_exposure"] - layer["baseline_median_exposure"] == D("-.2")
    assert layer["sum_exit_fills"] == 11 and layer["baseline_sum_exit_signals"] == 0
    del signals["non_subscription"]
    with pytest.raises(ValueError, match="rights scenario"):
        report.summarize(signals)


def test_no_complete_paths_has_no_invented_deltas(signals):
    for i in pairs.OFFSETS:
        _block(_pick(signals, "exit_thesis", i))
    report_data = report.summarize(signals)
    trial = report_data["comparisons"]["exit_thesis"][BASE]["60"]["continuous"]
    assert not trial["meets_three"] and trial["insufficient"]
    assert trial["by_settlement"][0]["median_tax_delta"] is None
    group = report_data["groups"]["exit_thesis"]["60"]["continuous"][0]
    assert not group["complete"] and group["worst_drawdown"] is None


def test_invalid_fees_funds_signal_counts_and_evidence_are_rejected(signals):
    for change in (
        dict(execution_sha256=""), dict(holdings_sha256=""), dict(fund_exposure="0.1"),
        dict(cagr="0"), dict(friction="0"), dict(tax="-1"), dict(exposure=.5),
    ):
        data = deepcopy(signals)
        _pick(data, BASE, 0).update(change)
        with pytest.raises(ValueError):
            report.summarize(data)
    for name, changes in (
        ("exit_break", dict(exit_orders=-1)), ("exit_break", dict(exit_fills=2)),
        ("exit_hold", dict(exit_signals=2, exit_orders=1)), (BASE, dict(exit_signals=1)),
    ):
        data = deepcopy(signals)
        _pick(data, name, 0)["audit"].update(changes)
        with pytest.raises(ValueError):
            report.summarize(data)
    for overrides in (
        dict(tariff="legacy"), dict(primary="old"), dict(baseline="old"), dict(exits={}),
    ):
        with pytest.raises(ValueError):
            report.summarize({**signals, "rules": {**signals["rules"], **overrides}})
    with pytest.raises(ValueError):
        report.summarize({**signals, "costs": [m.contract() for m in report.orders.TARIFFS]})


def test_full_disclosure_comparisons_are_bound_to_reports_and_controls(monkeypatch):
    from scripts.research import replay_disclosed_stock as study, replay_pure_rights as side

    data = _data(monkeypatch, study.CONTROL)
    for window in (data["continuous"], *data["windows"]):
        seed = [r for r in window["accounts"] if r["name"] == "exit_daily"]
        window["accounts"].extend(dict(r, name=p) for p in study.d.NAMES for r in seed)
    panel = dict(
        version=report.selection.VERSION, watch_version=report.selection.WATCH_VERSION,
        sessions=1440, calendar=digest(0),
    )
    base = study.base.rules(panel, dict.fromkeys(study.base.CONTROL, "1"*64))
    flags = dict(research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False)
    proof = dict(
        **flags, calendar=digest(0), version=study.SOURCE, sessions=1440,
        ordinary_complete=dict(value=12, income=1), observations_sha256="1"*64,
        industry_control=study.industry_evidence([(day, (), ()) for day in range(1440)]),
        documents_sha256="2"*64,
    )
    provenance = dict(
        **flags, scope_sha256="a"*64, receipts_sha256="b"*64, values_sha256="c"*64,
    )
    data.update(
        version=study.SOURCE, names=list(study.NAMES), plan=study.PLAN,
        rules=study.rules(base, proof, provenance), base_original_sha256="9"*64,
        personal_checks=dict.fromkeys(study.CONTROL, "0"*64),
    )
    assert side._rules(data) == data["rules"]
    summary = report.summarize(data)
    assert summary["source_version"] == study.SOURCE and summary["plan"] == study.PLAN
    assert summary["primary"] == study.d.PRIMARY
    for a, b in study.d.CONTROLS:
        assert b in summary["comparisons"][a]
    for bad in (
        dict(filing_sha256="0"*64), dict(disclosures_sha256="0"*64),
        dict(primary="exit_b_cash"), dict(base_rules_sha256="0"*64),
    ):
        with pytest.raises(ValueError, match="unverified disclosure"):
            report._contract(dict(data, rules=dict(data["rules"], **bad)))
    with pytest.raises(ValueError, match="unverified disclosure"):
        report._contract(dict(data, costs=[]))
    with pytest.raises(ValueError, match="unverified disclosure"):
        report._contract(dict(data, names=data["names"][:-1]))
