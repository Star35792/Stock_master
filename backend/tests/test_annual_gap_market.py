"""Synthetic listed cohorts exercising the real statement comparator, without any store."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal as D, localcontext
from types import MappingProxyType, SimpleNamespace

import pytest

from scripts.ingest import annual_gap_market as gap

fm, check, missing, store = gap.annual, gap.check, gap.missing, gap.store
YEAR = 2022
GAP, OVERLAP, SINGLE, BASE = "000001.SZ", "002717.SZ", "600001.SH", "600005.SH"
NAMES = GAP, OVERLAP, SINGLE, BASE
DAY = date(2023, 4, 30)
OBSERVED = datetime(2025, 6, 1, tzinfo=UTC)
AMOUNTS = dict(
    parent_holder_net_profit=D(7), basic_eps=D("0.07"), profit_total=D(10),
    income_tax_expense=D(2), net_profit=D(8), act_cash_flow_net=D(11),
    invest_cash_flow_net=D(-4), financing_cash_flow_net=D(-5),
    cash_equivalents_net_addition=D(2), assets_total=D(100), total_debt=D(40),
    holder_equity_total=D(60),
)


def _ref(batch, kind, source=fm.EM):
    return fm.Reference(source, kind, batch, store.digest([batch]), OBSERVED)


def _f10(symbol, kind, fields):
    values = {key: fields.get(key) for key in missing.f10.NUMERIC[kind]}
    return dict(
        SECUCODE=symbol, ORG_CODE="10"+symbol[:6], ORG_TYPE="通用", REPORT_TYPE="年报",
        REPORT_DATE=f"{YEAR}-12-31 00:00:00", NOTICE_DATE=str(DAY), UPDATE_DATE="2024-04-29",
        CURRENCY="CNY", **values,
    )


@pytest.fixture
def sample(monkeypatch):
    monkeypatch.setattr(gap, "LISTED", len(NAMES))
    monkeypatch.setattr(fm, "YEARS", (YEAR,))
    monkeypatch.setattr(missing.annual, "YEARS", (YEAR,))
    monkeypatch.setattr(missing, "EXPECTED_NAMES", len(NAMES))
    monkeypatch.setattr(missing, "EXPECTED_GAPS", 2)
    monkeypatch.setattr(missing, "EXTRA", {(OVERLAP, YEAR)})
    lives = {s: (date(2020, 1, 1), None) for s in NAMES}
    hi, east, summaries, rows = {}, {}, {}, {}
    raw = {key: AMOUNTS[k] for k, key in gap.F10.items()}
    raw.update(END_CCE=D(12), BEGIN_CCE=D(10), RATE_CHANGE_EFFECT=D(0))
    for i, s in enumerate(NAMES, 1):
        org = "10"+s[:6]
        if s in (BASE, OVERLAP):
            summaries[s, YEAR] = fm._Part(
                _ref(10*i, "summary"), (DAY, DAY, DAY), (D(7), D("0.07")), org,
            )
        for j, (report, kind) in enumerate(check.REPORTS.items(), 1):
            batch = 10*i+j
            key = s, YEAR, kind
            if s != SINGLE:
                hi[key] = fm._Part(
                    _ref(batch, kind, fm.HI), (DAY,),
                    tuple(AMOUNTS[k] for k in fm.METRICS[kind]),
                )
            if s in (BASE, OVERLAP):
                east[key] = check._Detail(
                    _ref(100+batch, report), DAY, org, "2",
                    tuple(raw.get(k) for k in check.em.NUMERIC[report]),
                )
            if s != BASE:
                rows[key] = _ref(200+batch, kind), _f10(s, kind, raw)
    proof = dict(
        total=dict(listed=len(NAMES)), comparison_sha256=store.digest("base"),
        tolerance=dict(amount="0.01", eps="0.0001"),
    )
    base = check.Crosscheck(
        *map(MappingProxyType, (lives, hi, east, summaries, {})), json.dumps(proof),
    )
    plan = missing._scope(lives, summaries)
    info = dict(
        version=missing.f10.VERSION, dataset=store.MISSING, raw_only=True, pit_verified=False,
        targets=len(plan.targets), targets_sha256=store.digest(plan.targets),
        all_requests_archived=True,
    )
    h = SimpleNamespace(rows=rows, base=base, hi=hi, east=east, summaries=summaries, info=info)
    supplement = object()

    def offline(*, supplement):
        assert supplement is h.supplement
        return base

    def source():
        return rows, dict(
            info, received=len(rows), observations_sha256=store.digest(sorted(rows.items())),
        )

    h.supplement = supplement
    monkeypatch.setattr(gap, "read_supplement", lambda: supplement)
    monkeypatch.setattr(check, "load_crosscheck", offline)
    monkeypatch.setattr(missing, "load", source)
    return h


def test_gap_counts_eastmoney_once_separates_inferred_net_profit_and_preserves_raw(sample):
    original = sample.base.lookup(GAP, YEAR)
    data = gap.load()
    proof = data.proof
    all_rows, selected = proof["total"], proof["targets"]
    assert (all_rows["listed"], selected["listed"]) == (4, 3)
    assert proof["diagnostic_only"] and not proof["pit_verified"]
    assert not proof["automatic_promotion"]
    assert all_rows["groups"]["three_tables"] == dict(
        hithink=3, dmsk=2, f10=3, eastmoney_union=4, f10_added=2, both_suppliers=3,
    )
    for kind in fm.METRICS:
        table = all_rows["tables"][kind]
        assert table["f10_added"] == 2 and table["one_supplier"] == 1
        assert table["dmsk_f10_matched"] == table["dmsk_f10_overlap"] == 1
    parent = all_rows["fields"][check.PARENT]
    assert parent["confirmed"] == 3 and parent["same_source_exact"] == 2
    assert parent["confirmed_before"] == 2 and parent["confirmed_gain"] == 1
    assert parent["confirmed_loss"] == 0
    assert parent["eastmoney_union"] == 4 and parent["both_suppliers"] == 3
    assert selected["fields"]["assets_total"]["confirmed"] == 2
    assert all_rows["groups"]["anchors"]["confirmed"] == 3
    assert all_rows["fields"]["net_profit"]["agreement"] == 3
    assert all_rows["fields"]["net_profit"]["direct_match"] == 2
    assert all_rows["fields"]["net_profit"]["confirmed"] == 2
    assert all_rows["fields"]["net_profit"]["confirmed_gain"] == 2
    assert data.lookup(BASE, YEAR)["states"]["net_profit"]["basis"] == "derived"
    assert data.lookup(OVERLAP, YEAR)["states"]["net_profit"]["basis"] == "f10"
    assert data.unresolved() == ((SINGLE, YEAR), (BASE, YEAR))
    assert data.unresolved("anchors") == data.unresolved("assets_total") == ((SINGLE, YEAR),)
    assert data.unresolved("income", targets_only=True) == ((SINGLE, YEAR),)
    assert data.lookup(GAP, YEAR-1) is None
    assert data.lookup(GAP, YEAR)["original"] == original == sample.base.lookup(GAP, YEAR)
    row = data.lookup(GAP, YEAR)
    assert row["hithink"] == row["eastmoney"] == row["f10"] == AMOUNTS
    assert row["refs"]["f10"]["income"]["org_code"] == "10000001"
    assert row["refs"]["f10"]["income"]["update_date"] == "2024-04-29"
    assert row["f10_other"]["RATE_CHANGE_EFFECT"] == 0
    assert data.lookup(SINGLE, YEAR)["states"][check.PARENT]["cross"] == "eastmoney_only"
    row["hithink"].clear()
    row["refs"]["f10"].clear()
    selected.clear()
    assert data.lookup(GAP, YEAR)["hithink"] == AMOUNTS and data.proof["targets"]["listed"] == 3


def test_pairwise_same_supplier_conflict_cannot_be_hidden_by_choosing_closest_route(sample):
    key = OVERLAP, YEAR
    sample.summaries[key] = sample.summaries[key]._replace(values=(D("7.01"), D("0.07")))
    sample.rows[*key, "income"][1]["PARENT_NETPROFIT"] = D("6.99")
    data = gap.load()
    item = data.lookup(*key)
    assert item["original"]["states"][check.PARENT] == "exact"
    assert item["states"][check.PARENT]["cross"] == "same_source_conflict"
    assert item["eastmoney"][check.PARENT] is None
    assert item["dmsk"][check.PARENT] == D(7)
    assert item["summary"][check.PARENT] == D("7.01")
    assert item["f10"][check.PARENT] == D("6.99")
    assert key in data.issues()["same_source_conflict."+check.PARENT]
    assert data.proof["targets"]["tables"]["income"]["same_source_conflict"] == 1


def test_cross_supplier_mismatch_and_same_vendor_overlap_are_distinct(sample):
    sample.rows[GAP, YEAR, "cash_flow"][1]["NETCASH_OPERATE"] = D(90)
    sample.rows[OVERLAP, YEAR, "balance"][1]["TOTAL_LIABILITIES"] = D(52)
    data = gap.load()
    assert data.lookup(GAP, YEAR)["deltas"]["act_cash_flow_net"] == -79
    assert data.lookup(GAP, YEAR)["states"]["act_cash_flow_net"]["cross"] == "mismatch"
    assert data.lookup(OVERLAP, YEAR)["dmsk_f10"]["balance"] == "mismatch"
    assert data.proof["total"]["tables"]["cash_flow"]["cross_conflict"] == 1
    assert data.proof["targets"]["tables"]["balance"]["confirmed_loss"] == 1
    assert data.proof["targets"]["tables"]["balance"]["confirmed_gain"] == 1
    assert (OVERLAP, YEAR) in data.unresolved("total_debt")


def test_late_or_inconsistent_evidence_does_not_count_as_confirmed(sample):
    sample.rows[GAP, YEAR, "income"][1]["UPDATE_DATE"] = "2026-01-02"
    sample.rows[GAP, YEAR, "balance"][1]["TOTAL_EQUITY"] = D(80)
    sample.rows[OVERLAP, YEAR, "cash_flow"][1]["ORG_CODE"] = "123"
    data = gap.load()
    row = data.lookup(GAP, YEAR)
    assert row["states"][check.PARENT]["direct_match"]
    assert not row["states"][check.PARENT]["confirmed"]
    assert not row["states"]["assets_total"]["confirmed"]
    assert ("f10", "balance") in row["blocked_tables"]
    assert data.lookup(OVERLAP, YEAR)["states"][check.PARENT]["cross"] == "issuer_conflict"
    assert data.proof["targets"]["fields"][check.PARENT]["confirmed"] == 0


def test_sparse_coverage_nullable_values_and_original_tolerances(sample):
    del sample.rows[GAP, YEAR, "balance"]
    sample.info["all_requests_archived"] = False
    income = sample.rows[GAP, YEAR, "income"][1]
    income.update(PARENT_NETPROFIT=D("7.01"), BASIC_EPS=D("0.07011"), UPDATE_DATE=None)
    sample.rows[GAP, YEAR, "cash_flow"][1]["NETCASH_INVEST"] = None
    with localcontext(prec=3):
        data = gap.load()
        row = data.lookup(GAP, YEAR)
    assert row["states"][check.PARENT]["cross"] == "rounded"
    assert row["states"][check.EPS]["cross"] == "mismatch"
    assert row["states"]["assets_total"]["cross"] == "hithink_only"
    assert row["states"]["invest_cash_flow_net"]["cross"] == "hithink_only"
    assert not data.proof["f10"]["all_requests_archived"]


def test_no_archived_f10_results_do_not_invent_coverage(sample):
    sample.rows.clear()
    sample.info["all_requests_archived"] = False
    data = gap.load()
    proof = data.proof
    stats = proof["total"]["fields"][check.PARENT]
    assert stats["confirmed_before"] == stats["confirmed"] == 2
    assert stats["confirmed_gain"] == stats["confirmed_loss"] == 0
    assert stats["one_supplier"] == 1 and stats["neither"] == 1
    assert data.lookup(SINGLE, YEAR)["states"][check.PARENT]["cross"] == "missing"
    assert data.unresolved(check.PARENT) == ((GAP, YEAR), (SINGLE, YEAR))
    stats["confirmed_gain"] = 1
    with pytest.raises(ValueError, match="unreconciled"):
        gap._reconcile(proof["total"])


@pytest.mark.parametrize("bad", ["universe", "period", "extra", "amount", "receipt", "hash"])
def test_changed_scope_lineage_and_imprecise_amounts_fail_closed(sample, monkeypatch, bad):
    k = GAP, YEAR, "income"
    ref, values = sample.rows[k]
    if bad == "universe":
        monkeypatch.setattr(gap, "LISTED", 5)
    elif bad == "period":
        values["REPORT_DATE"] = "2023-12-31"
    elif bad == "extra":
        sample.rows[BASE, YEAR, "income"] = (ref, dict(values, SECUCODE=BASE))
    elif bad == "amount":
        values["NETPROFIT"] = 0.1
    elif bad == "receipt":
        sample.rows[k] = ref._replace(source=fm.HI), values
    else:
        sample.info["targets_sha256"] = "0"*64
    with pytest.raises(ValueError):
        gap.load()
