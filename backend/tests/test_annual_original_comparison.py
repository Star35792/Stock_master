"""Do not let contemporary copies rewrite point-in-time issuer observations."""

from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Box

import pytest

from scripts.ingest import (
    annual_original_comparison as a,
    collect_annual_mirrors as groups,
)

KEY = "600019.SH", 2023
DAY = date(2024, 3, 31)


def sample():
    stated = dict.fromkeys(a.SHARED, D(10))
    record = Box(symbol=KEY[0], year=KEY[1], **stated, revenue=D(100), adjusted_parent_profit=D(9))
    origin = Box(report=record, batch_id=1, sha256="a"*64, day=DAY, received=date(2026, 1, 1))
    event = Box(symbol=KEY[0], year=KEY[1], day=DAY, status="matched", invalidated=date(2024, 5, 2))
    row = dict(
        symbol=KEY[0], year=KEY[1], diagnostic_only=True, pit_verified=False,
        hithink=stated.copy(), dmsk=stated.copy(), f10=stated.copy(), summary=stated.copy(),
        f10_other={}, eastmoney_other={
            "OPERATE_INCOME": D(100), "DEDUCT_PARENT_NETPROFIT": D(9), "TOTAL_OPERATE_INCOME": D(0),
        },
        issues=(), blocked_tables=(), states={k: dict(confirmed=True) for k in a.SHARED},
    )
    return origin, event, row


def test_contemporaneous_copy_is_one_vote_and_later_versions_are_flagged():
    o, e, row = sample()
    rows = Box(
        proof=dict(
            version=a.gap.VERSION, diagnostic_only=True, automatic_promotion=False,
            pit_verified=False, comparison_sha256="b"*64,
        ),
        lookup=lambda *args: row,
    )
    original = Box(
        verify=lambda: None, directory={KEY: e}, originals={KEY: o},
        proof={"version": a.issuer.VERSION, "values_sha256": "a"*64},
    )
    audit = a.compare(original, rows)
    assert audit["vectors"]["both_profit_cash"] == {"agree": 1}
    assert audit["vectors"]["eastmoney_strategy"] == {"agree": 1}
    assert audit["by_key"]["600019.SH/2023"]["subsequent_notice"] == e.invalidated
    row["f10"]["act_cash_flow_net"] = D(100000)
    row["f10_other"]["DEDUCT_PARENT_NETPROFIT"] = D(-9)
    audit = a.compare(original, rows)
    for name in ("act_cash_flow_net", "adjusted_parent_profit"):
        assert audit["fields"]["eastmoney."+name]["same_source_conflict"] == 1
    assert audit["vectors"]["both_profit_cash"] == {"insufficient": 1}
    assert o.report.adjusted_parent_profit == D(9)
    assert not audit["pit_verified"] and audit["diagnostic_only"]
    row["year"] += 1
    with pytest.raises(ValueError, match="unexpected identity"):
        a.compare(original, rows)


def test_holes_invalidated_and_issuer_conflicts_never_agree():
    o, e, row = sample()
    row["issues"] = ("issuer_conflict",)
    row["blocked_tables"] = (("hithink", "cash_flow"),)
    data = a._case(KEY, o, e, row)
    assert data["states"]["eastmoney"][a.check.PARENT] == "issuer_conflict"
    assert data["states"]["hithink"]["act_cash_flow_net"] == "blocked"
    assert data["vectors"]["both_profit_cash"] == "insufficient"
    assert a._case(KEY, o, e, None)["vectors"]["both_profit_cash"] == "insufficient"
    o.report.revenue = None
    assert a._case(KEY, o, e, row)["states"]["eastmoney"]["revenue"] == "missing_original"
    o.report.revenue = 100.0
    with pytest.raises(ValueError, match="invalid annual"):
        a._case(KEY, o, e, row)


def test_bank_audit_verifies_parent_profit_only_and_never_fills_missing_values():
    o, e, row = sample()
    with pytest.raises(ValueError, match="unexpected identity"):
        a._case(KEY, o, e, row, bank=True)
    o.report = Box(symbol=KEY[0], year=KEY[1], basis="group", parent_holder_net_profit=D("10"))
    record = a._case(KEY, o, e, row, bank=True)
    assert record["vectors"] == {
        "hithink_parent": "agree", "eastmoney_parent": "agree", "both_parent": "agree",
    }
    assert record["states"]["eastmoney"] == {a.check.PARENT: "exact"}
    o.report.parent_holder_net_profit = None
    record = a._case(KEY, o, e, row, bank=True)
    assert record["vectors"]["both_parent"] == "insufficient"
    assert o.report.parent_holder_net_profit is None


def test_epsilon_requires_same_sign_and_vendor_to_vendor_consistency():
    o, e, row = sample()
    row["hithink"]["basic_eps"] = D("10.0001")
    row["hithink"]["act_cash_flow_net"] = D("10.01")
    row["f10"]["act_cash_flow_net"] = D("9.99")
    row["states"]["act_cash_flow_net"]["confirmed"] = False
    data = a._case(KEY, o, e, row)
    assert data["vectors"]["both_profit_cash"] == "vendors_disagree_or_blocked"
    assert data["states"]["hithink"]["basic_eps"] == "rounded"
    assert data["states"]["eastmoney"]["act_cash_flow_net"] == "rounded"
    o.report.basic_eps = D("-0.00001")
    row["hithink"]["basic_eps"] = D("0.00001")
    assert a._case(KEY, o, e, row)["states"]["hithink"]["basic_eps"] == "mismatch"


def test_three_impartial_cohorts_preserve_existing_queries(monkeypatch):
    from scripts.ingest import collect_annual_missing as gap, collect_baostock_annual as bao
    raw = [KEY, ("000001.SZ", 2021), ("600019.SH", 2022)]
    monkeypatch.setattr(groups.scope, "read", lambda *_: (KEY,))
    monkeypatch.setattr(gap, "scope", lambda: Box(targets=raw[:2]))
    monkeypatch.setattr(bao, "plan", lambda _: ((), raw, {}))
    assert groups.targets_for("x") == (KEY,)
    assert groups.targets_for("x", missing=True) == (raw[1],)
    assert groups.targets_for("x", conflicts=True) == (raw[2],)
    with pytest.raises(ValueError, match="one disjoint"):
        groups.targets_for("x", missing=True, conflicts=True)
