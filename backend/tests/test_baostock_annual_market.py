"""Only already parsed synthetic company-years enter the BaoStock diagnostic."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from types import SimpleNamespace

import pytest

from scripts.ingest import baostock_annual_market as audit
from tests.test_annual_direct_profit import _item
from tests.test_annual_gap_market import (
    BASE,
    DAY,
    GAP,
    NAMES,
    OVERLAP,
    SINGLE,
    sample as gap_sample,  # noqa: F401
)
from tests.test_baostock_annual import SYMBOL, YEAR, parsed

LABEL = f"{SYMBOL}/{YEAR}"


def _values(profit, cash, assets, debt):
    return dict(
        net_profit=D(profit), parent_holder_net_profit=D("-3"), act_cash_flow_net=D(cash),
        assets_total=D(assets), total_debt=D(debt),
    )


@pytest.fixture
def evidence():
    gap = dict(
        symbol=SYMBOL, year=YEAR, targeted=True,
        hithink=_values(-3, 1, 10, 4), f10=_values(-4, 1, 12, 4),
        dmsk=dict(act_cash_flow_net=D(1), assets_total=D(10), total_debt=D(4)),
        derived=dict(net_profit=D(-3)), summary=dict(parent_holder_net_profit=D("-3")),
        refs=dict(f10=dict.fromkeys(audit.TABLES.values(), {})),
    )
    report = SimpleNamespace(
        symbol=SYMBOL, year=YEAR, parent_holder_net_profit=D(-3), act_cash_flow_net=D(1),
        basic_eps=D("-0.9"), revenue=D(80),
    )
    origin = SimpleNamespace(
        report=report, day=date(2023, 4, 25), received=date(2026, 12, 1),
        sha256="9"*64, batch_id=40,
    )
    inputs = dict(
        profit=parsed("profit", netProfit="-3", epsTTM="-0.9", MBRevenue="80"),
        cash=parsed("cash", CFOToNP="-0.333333"), balance=parsed("balance", liabilityToAsset="0.4"),
    )
    rows = {(SYMBOL, YEAR, k): (i, item) for i, (k, item) in enumerate(inputs.items(), 1)}
    market = SimpleNamespace(lookup=lambda s, y: gap if (s, y) == (SYMBOL, YEAR) else None)
    return market, rows, {(SYMBOL, YEAR): origin}, gap


def test_signed_differences_per_route_without_counting_summary_or_parent_profit(evidence):
    panel, rows, originals, gap = evidence
    untouched = deepcopy(gap)
    with localcontext(prec=3):
        proof = audit.compare(panel, rows, originals)
    assert proof == json.loads(json.dumps(proof))
    assert proof["company_years"] == proof["originals"] == proof["f10_overlap"] == 1
    assert proof["requested"] == proof["returned"] == 3
    assert not proof["pit_verified"] and not proof["automatic_promotion"]
    assert not proof["currency_verified"]
    assert proof["fields"]["MBRevenue"]["present"] == proof["fields"]["epsTTM"]["present"] == 1
    assert set(proof["indicators"]) == {"netProfit", "CFOToNP", "liabilityToAsset"}
    np = proof["indicators"]["netProfit"]
    assert np["hithink"]["agree"] == np["dmsk_derived"]["agree"] == 1
    assert np["f10"]["conflict"] == 1 and "summary" not in np and "original" not in np
    row = proof["by_key"][LABEL]
    assert row["observed"]["netProfit"] == "-3" and row["net_profit_references"]["f10"] == "-4"
    assert row["parent_references"]["f10"] == row["original"]["parent"] == "-3"
    assert row["states"]["CFOToNP"] == dict(
        hithink="rounded", f10="conflict", dmsk_derived="rounded",
        issuer_cash_bao_profit="rounded",
    )
    assert row["states"]["liabilityToAsset"]["hithink"] == "exact"
    assert row["states"]["liabilityToAsset"]["f10"] == "conflict"
    assert proof["exceptions"]["conflict.netProfit.f10"] == [LABEL]
    assert gap == untouched
    assert proof == audit.compare(panel, dict(reversed(rows.items())), originals)


def test_empty_request_null_cell_out_of_scope_and_true_zero_are_separate(evidence):
    panel, rows, _, gap = evidence
    rows[SYMBOL, YEAR, "cash"] = 2, None
    rows[SYMBOL, YEAR, "profit"] = 1, parsed("profit", netProfit="0")
    del rows[SYMBOL, YEAR, "balance"]
    rows["600338.SH", 2023, "balance"] = 5, parsed("balance", symbol="600338.SH", year=2023)
    gap["hithink"]["net_profit"] = D(0)
    gap["f10"]["net_profit"] = D("0.001")
    result = audit.compare(panel, rows)
    assert result["company_years"] == 2 and result["requested"] == 3
    assert result["returned"] == 2 and not result["originals"]
    assert result["fields"]["CFOToNP"]["no_record"] == 1
    assert result["fields"]["liabilityToAsset"]["blank"] == 1
    assert result["fields"]["netProfit"]["present"] == 1
    assert result["fields"]["netProfit"]["zero"] == 1
    assert result["fields"]["CFOToNP"]["zero"] == result["fields"]["liabilityToAsset"]["zero"] == 0
    row = result["by_key"][LABEL]
    assert row["unrequested"] == ["balance"] and row["no_record"] == ["cash"]
    assert row["states"]["netProfit"]["hithink"] == "exact"
    assert row["states"]["netProfit"]["f10"] == "conflict"
    assert result["exceptions"]["outside_annual_panel"] == ["600338.SH/2023"]
    assert row["original"] is None


def test_ratio_hypotheses_never_divide_by_zero_or_reverse_engineer_amounts(evidence):
    panel, rows, originals, gap = evidence
    gap["f10"].update(net_profit=D(0), assets_total=D(-1))
    gap["hithink"].update(assets_total=D(0), total_debt=D(0), act_cash_flow_net=None)
    report = audit.compare(panel, rows, originals)
    cash = report["indicators"]["CFOToNP"]
    assert cash["f10"]["zero_denominator"] == 1 and cash["f10"]["comparable"] == 0
    assert cash["hithink"]["missing_reference"] == 1
    balance = report["indicators"]["liabilityToAsset"]
    assert balance["hithink"]["zero_denominator"] == balance["f10"]["invalid_denominator"] == 1
    assert "act_cash_flow_net" not in report["by_key"][LABEL]["observed"]


def test_different_publication_dates_block_mixed_cash_ratio_but_preserve_observations(evidence):
    panel, rows, originals, gap = evidence
    gap["refs"]["f10"]["cash_flow"] = dict(
        notice_date="2023-04-25 00:00:00", update_date="2024-04-30 00:00:00", batch_id=77,
    )
    rows[SYMBOL, YEAR, "cash"] = 2, parsed("cash", CFOToNP="-0.333333", pubDate="2023-04-26")
    result = audit.compare(panel, rows, originals)
    row = result["by_key"][LABEL]
    assert row["states"]["CFOToNP"]["issuer_cash_bao_profit"] == "different_notice"
    assert row["pub_dates"]["cash"] == "2023-04-26"
    assert result["exceptions"]["different_publication_dates"] == [LABEL]
    assert result["exceptions"]["different_notice.cash"] == [LABEL]
    assert result["by_kind"]["cash"]["different_f10_notice"] == 1
    assert row["f10_refs"]["cash_flow"]["update_date"] == "2024-04-30 00:00:00"


@pytest.mark.parametrize("source", ["hithink", "f10", "eastmoney"])
@pytest.mark.parametrize("table,affected", [
    ("income", {"netProfit", "CFOToNP"}), ("cash_flow", {"CFOToNP"}),
    ("balance", {"liabilityToAsset"}),
])
def test_invalid_tables_exclude_only_dependent_source_and_fields(evidence, source, table, affected):
    market, rows, originals, gap = evidence
    gap["f10"] = dict(gap["hithink"])
    gap["blocked_tables"] = ((source, table),)
    result = audit.compare(market, rows, originals)
    for metric, routes in result["indicators"].items():
        for path, counts in routes.items():
            provider = "eastmoney" if path.startswith("dmsk") else path
            if metric in affected and provider == source:
                assert counts["blocked_table"] == counts["excluded"] == 1
                assert counts["exact"] == counts["agree"] == counts["comparable"] == 0
                assert result["exceptions"][f"blocked_table.{metric}.{path}"] == [LABEL]
            else:
                assert counts["comparable"] == counts["agree"] == 1
                assert not counts["excluded"]
    record = result["by_key"][LABEL]
    assert record["blocked_tables"] == [[source, table]]
    assert record["net_profit_references"]["f10"] == "-3"


def test_eastmoney_identity_conflict_does_not_affect_independent_issuer_or_hithink(evidence):
    market, rows, originals, gap = evidence
    gap["f10"] = dict(gap["hithink"])
    gap["issues"] = ("issuer_conflict",)
    result = audit.compare(market, rows, originals)
    record = result["by_key"][LABEL]
    assert record["issuer_conflict"] and result["f10_overlap"] == 1
    for routes in result["indicators"].values():
        for provider, counts in routes.items():
            if provider in ("hithink", "issuer_cash_bao_profit"):
                assert counts["comparable"] == counts["agree"] == 1
            else:
                assert counts["issuer_conflict"] == counts["excluded"] == 1
                assert counts["comparable"] == counts["agree"] == counts["conflict"] == 0


def test_ignore_cross_vendor_mismatch_but_quarantine_unresolved_same_source_amount(evidence):
    market, rows, originals, gap = evidence
    gap["states"] = dict(
        net_profit=dict(same_source="mismatch", cross="same_source_conflict"),
        assets_total=dict(same_source="exact", cross="mismatch"),
        parent_holder_net_profit=dict(same_source="mismatch", cross="same_source_conflict"),
    )
    routes = audit.compare(market, rows, originals)["indicators"]
    for metric in ("netProfit", "CFOToNP"):
        for path in ("f10", "dmsk_derived"):
            assert routes[metric][path]["same_source_conflict"] == 1
            assert not routes[metric][path]["comparable"]
        assert routes[metric]["hithink"]["agree"] == 1
    assert routes["liabilityToAsset"]["dmsk"]["comparable"] == 1
    gap["blocked_tables"] = (("f10", "income"), ("hithink", "income"))
    routes = audit.compare(market, rows, originals)["indicators"]
    for metric in ("netProfit", "CFOToNP"):
        assert routes[metric]["dmsk_derived"]["agree"] == 1
        assert routes[metric]["hithink"]["blocked_table"] == 1
        assert routes[metric]["f10"]["blocked_table"] == 1
    assert routes["CFOToNP"]["issuer_cash_bao_profit"]["agree"] == 1


@pytest.mark.parametrize("bad", ["batch", "kind", "period", "date", "amount", "original", "gap"])
def test_changed_identity_or_precision_is_rejected(evidence, bad):
    panel, rows, originals, gap = evidence
    key = SYMBOL, YEAR, "profit"
    _, profit = rows[key]
    if bad == "batch":
        rows[key] = 2, profit
    elif bad == "kind":
        rows[key] = 1, replace(profit, kind="cash")
    elif bad == "period":
        rows[key] = 1, replace(profit, stat_date=date(2021, 12, 31))
    elif bad == "date":
        rows[key] = 1, replace(profit, pub_date=profit.stat_date)
    elif bad == "amount":
        gap["hithink"]["act_cash_flow_net"] = 0.1
    elif bad == "original":
        originals[SYMBOL, YEAR].report.year = 2023
    else:
        gap["year"] = YEAR+1
    with pytest.raises(ValueError):
        audit.compare(panel, rows, originals)


@pytest.fixture
def direct(monkeypatch, gap_sample):  # noqa: F811
    """Bind a synthetic four-company panel using the real direct reconciliation."""
    pm, store = audit.pm, audit.pm.store
    direct_rows = {(s, YEAR): _item(s) for s in NAMES}
    bao_rows = {
        (s, YEAR, "profit"): (500+i, parsed("profit", symbol=s, netProfit="8", pubDate=str(DAY)))
        for i, s in enumerate(NAMES)
    }

    def inputs():
        panel = pm.gap.load()
        keys = sorted(direct_rows)
        digest = store.digest([(k, *direct_rows[k]) for k in keys])
        monkeypatch.setattr(pm, "PRIOR", panel.proof["comparison_sha256"])
        monkeypatch.setattr(pm, "RAW", digest)
        monkeypatch.setattr(pm, "COMPARED", 3)
        monkeypatch.setattr(audit, "DIRECT_SCOPE", store.digest(sorted((s, YEAR) for s in NAMES)))
        observations = []
        for key, (batch, record) in sorted(bao_rows.items()):
            if key[-1] == "profit":
                value = (record.pub_date, record.values["netProfit"]) if record else None
                observations.append((key, batch, value))
        monkeypatch.setattr(audit, "BAO_PROFIT", store.digest(observations))
        proof = dict(
            dataset=store.GINCOME, observations_sha256=digest, keys_sha256=store.digest(keys),
            rows=len(keys), pages=80, diagnostic_only=True, research_only=True,
            pit_verified=False, automatic_promotion=False,
        )
        return panel, bao_rows, direct_rows, proof

    return SimpleNamespace(bao=bao_rows, raw=direct_rows, inputs=inputs, gap=gap_sample)


def test_direct_counts_two_and_three_suppliers_without_changing_original_comparison(direct):
    direct.bao[GAP, YEAR, "profit"] = 600, None
    direct.bao[OVERLAP, YEAR, "profit"] = 601, parsed("profit", symbol=OVERLAP, netProfit="8.02")
    args = direct.inputs()
    before, raw = audit.compare(*args[:2]), deepcopy(direct.raw)
    with localcontext(prec=2):
        result = audit.compare_direct(*args)
    assert result == json.loads(json.dumps(result))
    assert result["research_only"] and result["diagnostic_only"] and result["ex_post"]
    assert not result["currency_verified"] and not result["pit_verified"]
    assert not result["automatic_promotion"] and result["company_years"] == 4
    assert result["by_year"][str(YEAR)] == result["total"]
    assert result["total"]["coverage"]["bao_no_record"] == 1
    pair = result["total"]["pairs"]["bao_gincome"]
    assert pair["comparable"] == 3 and pair["same_day_agree"] == 2
    assert pair["different_day_conflict"] == 1 and pair["excluded"] == 1
    triple = result["total"]["three_way"]
    assert triple["comparable"] == 2 and triple["incomplete"] == 2
    assert triple["agree"] == triple["exact"] == triple["same_day_agree"] == 1
    assert triple["conflict"] == triple["different_day_conflict_agree_hithink_gincome"] == 1
    assert triple == result["total"]["three_way_both_equations"]
    row = result["by_key"][f"{OVERLAP}/{YEAR}"]
    assert row["pairs"]["bao_gincome"]["delta"] == "0.02"
    assert row["pub_dates"]["gincome"] == str(DAY) != row["pub_dates"]["bao"]
    assert row["values"]["gincome"] == "8" and row["batches"]["bao"] == 601
    assert result["by_key"][f"{SINGLE}/{YEAR}"]["values"]["hithink"] is None
    assert result == audit.compare_direct(args[0], dict(reversed(args[1].items())), *args[2:])
    assert raw == direct.raw and before == audit.compare(*args[:2])


def test_direct_three_pairs_required_even_when_two_match_within_one_cent(direct):
    direct.bao[BASE, YEAR, "profit"] = 601, parsed(
        "profit", symbol=BASE, netProfit="7.99", pubDate=str(DAY),
    )
    direct.raw[BASE, YEAR] = _item(BASE, NETPROFIT=D("8.01"))
    result = audit.compare_direct(*direct.inputs())
    row = result["by_key"][f"{BASE}/{YEAR}"]
    assert row["pairs"]["bao_gincome"] == dict(status="conflict", delta="-0.02", same_day=True)
    assert row["pairs"]["bao_hithink"]["status"] == "rounded"
    assert row["pairs"]["hithink_gincome"]["status"] == "rounded"
    assert row["three_way"]["status"] == "conflict" and row["both_equations"]
    assert result["total"]["three_way"]["same_day_conflict_agree_bao_hithink_and_hithink_gincome"]


@pytest.mark.parametrize(("changes", "reason"), [
    (dict(MINORITY_INTEREST=D(9)), "blocked_table"),
    (dict(INCOME_TAX=D(1)), "blocked_table"),
    (dict(UPDATE_DATE="2026-01-01"), "blocked_table"),
    (dict(ORG_CODE="98765"), "issuer_conflict"),
    (dict(NETPROFIT=D("8.02"), INCOME_TAX=D("1.98"), MINORITY_INTEREST=D("1.02")),
     "same_source_conflict"),
])
def test_direct_excludes_damaged_gincome_without_vetoing_independent_pair(direct, changes, reason):
    direct.raw[BASE, YEAR] = _item(BASE, **changes)
    result = audit.compare_direct(*direct.inputs())
    row = result["by_key"][f"{BASE}/{YEAR}"]
    assert row["pairs"]["bao_gincome"]["status"] == reason
    assert row["pairs"]["hithink_gincome"]["status"] == reason
    assert row["pairs"]["bao_hithink"]["status"] == "exact"
    assert row["three_way"]["status"] == "incomplete"
    assert row["values"]["gincome"] is not None
    if reason == "same_source_conflict":
        assert row["same_source_conflicts"]["net_profit.derived.gincome"][-1] == "-0.02"


def test_direct_equations_missing_cell_zero_and_derived_only_are_distinct(direct):
    direct.raw[BASE, YEAR] = _item(BASE, NETPROFIT=None)
    direct.raw[OVERLAP, YEAR] = _item(OVERLAP, MINORITY_INTEREST=None)
    direct.bao[SINGLE, YEAR, "profit"] = 603, parsed("profit", symbol=SINGLE)
    direct.bao[GAP, YEAR, "profit"] = 604, parsed("profit", symbol=GAP, netProfit="0")
    result = audit.compare_direct(*direct.inputs())
    total = result["total"]
    assert total["coverage"]["bao_blank"] == total["coverage"]["bao_zero"] == 1
    assert total["pairs"]["bao_gincome"]["comparable"] == 2
    assert total["pairs_both_equations"]["bao_gincome"]["comparable"] == 1
    assert total["three_way"]["agree"] == 1 and not total["three_way_both_equations"]["agree"]
    assert result["by_key"][f"{BASE}/{YEAR}"]["values"]["gincome"] is None
    assert result["by_key"][f"{OVERLAP}/{YEAR}"]["equations"]["attribution"] == "missing"


def test_direct_tiny_loss_never_rounds_to_zero_and_no_agreeing_pair_is_explicit(direct):
    amounts = dict(NETPROFIT=D(0), TOTAL_PROFIT=D(2), PARENT_NETPROFIT=D(0))
    direct.gap.rows[GAP, YEAR, "income"][1].update(amounts)
    direct.raw[GAP, YEAR] = _item(GAP, MINORITY_INTEREST=D(0), **amounts)
    direct.bao[GAP, YEAR, "profit"] = 620, parsed("profit", symbol=GAP, netProfit="-0.001")
    result = audit.compare_direct(*direct.inputs())
    row = result["by_key"][f"{GAP}/{YEAR}"]
    assert row["pairs"]["bao_gincome"]["status"] == "conflict"
    assert row["pairs"]["bao_gincome"]["delta"] == "-0.001"
    assert row["three_way"]["pattern"] == "none_agree"
    assert result["total"]["three_way"]["different_day_conflict_none_agree"] == 1


def test_direct_hithink_failure_does_not_suppress_bao_gincome(direct):
    key = BASE, YEAR, "income"
    original = direct.gap.hi[key]
    fields = audit.pm.annual.METRICS["income"]
    changed = list(original.values)
    changed[fields.index("net_profit")] = D(9)
    direct.gap.hi[key] = original._replace(values=tuple(changed))
    row = audit.compare_direct(*direct.inputs())["by_key"][f"{BASE}/{YEAR}"]
    assert row["excluded"] == {"hithink": "blocked_table"}
    assert row["pairs"]["bao_gincome"]["status"] == "exact"
    assert row["pairs"]["bao_hithink"]["status"] == "blocked_table"
    assert row["three_way"]["status"] == "incomplete"


@pytest.mark.parametrize("bad", [
    "scope", "receipt", "row", "flag", "identity", "amount", "date", "lost_profit",
])
def test_direct_rejects_changed_inputs_before_reporting(direct, bad):
    args = direct.inputs()
    key = BASE, YEAR, "profit"
    if bad == "scope":
        del direct.bao[key]
    elif bad == "receipt":
        direct.bao[key] = direct.raw[BASE, YEAR][0], direct.bao[key][1]
    elif bad == "row":
        direct.raw[BASE, YEAR][2]["NETPROFIT"] = D(-3)
    elif bad == "flag":
        args[3]["automatic_promotion"] = True
    elif bad == "amount":
        direct.bao[key] = direct.bao[key][0], parsed(
            "profit", symbol=BASE, netProfit="8.01", pubDate=str(DAY),
        )
    elif bad == "date":
        direct.bao[key] = direct.bao[key][0], parsed("profit", symbol=BASE, netProfit="8")
    elif bad == "lost_profit":
        del direct.bao[key]
        direct.bao[BASE, YEAR, "cash"] = 610, None
    else:
        direct.bao[key] = 600, replace(direct.bao[key][1], year=2021)
    with pytest.raises(ValueError):
        audit.compare_direct(*args)
