from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Box

import pytest

from app.data_sources.bank_annual_text import BankReport
from scripts.ingest import (
    annual_evidence as store,
    annual_issuer as issuer,
    annual_issuer_market as filings,
    collect_annual_mirrors as copies,
)
from scripts.research import bank_stock_market as bank, disclosed_stock_market as ordinary

S = "601398.SH"
DAY = date(2024, 3, 29)
NEXT = date(2024, 4, 1)


def _market(*, basis="group", prior=D("19")):
    key = S, 2023
    origin = BankReport(
        S, 2023, D("1.45"), D("1.6"), D("200.15"), D("170.3"), {}, basis, D("20"), prior,
    )
    directory = {key: issuer.Index(S, 2023, DAY, None, "matched", "A", 35, ())}
    obs = date(2026, 12, 29)
    local = {key: filings.Original(origin, 38, "b"*64, DAY, obs, "dated")}
    proof = dict(
        version=filings.BANK_VERSION, directory=dict(selection=issuer.signature(directory)),
        scope_sha256=store.digest(sorted(directory)), values_sha256=filings._value_digest(local),
        research_only=True, pit_verified=False, automatic_promotion=False, ex_post=True,
    )
    return filings.Market(directory, local, obs, proof)


def _menus(label):
    class Close(dict):
        trends = {S: None}

    candidate = Box(symbol=S, industry=label)
    return {
        day: Box(day=day, close=Close(income=(candidate,) if i in (1, 2) else ()))
        for i, day in enumerate((date(2024, 3, 28), DAY, NEXT, date(2024, 4, 2)))
    }


@pytest.mark.parametrize("label", ["银行Ⅱ", "申万-4801"])
def test_legacy_and_current_bank_labels_need_original_evidence_after_announcement(label):
    market, menus = _market(), _menus(label)
    projected, facts = bank.project(menus, market)
    assert not any(projected.values())
    assert facts["watch"]["not_verified_locally"] == 2
    reports, facts = bank.project(menus, market, strict=False)
    assert not reports[DAY] and reports[NEXT][S].level == 3
    assert reports[NEXT][S].provision_coverage_ratio == D("200.15")
    assert reports[date(2024, 4, 2)][S] == reports[NEXT][S]
    assert facts["watch"]["available"] == 2 and facts["shortlisted"]["income"]["available"] == 1
    with pytest.raises(ValueError, match="wrong issuer profile"):
        ordinary.project(menus, market)
    with pytest.raises(ValueError, match="consolidated bank"):
        bank.project(menus, _market(basis="parent"), strict=False)
    data, missing = bank.project(menus, _market(prior=None), strict=False)
    assert not data[NEXT][S].level
    assert missing["shortlisted"]["income"]["missing_current_field"] == 1


def test_unknown_label_cannot_be_promoted_by_a_later_bank_report():
    values, facts = bank.project(_menus("未知"), _market(), strict=False)
    assert facts["documents"] == 0 and not any(values.values())
    with pytest.raises(ValueError, match="unverified bank coverage"):
        filings.load([(S, 2023)], bank=True)


def test_bank_scope_reuses_the_entire_previous_directory_page(monkeypatch):
    keys = [("600926.SH", 2023), (S, 2024)]
    monkeypatch.setattr(bank.scope, "KEYS", store.digest(keys))
    assert list(copies.plans(keys)) == [copies.SHARED_QUERY, (2024, (S,))]
    monkeypatch.setattr(copies, "SHARED_KEY", "f"*64)
    with pytest.raises(ValueError, match="changed shared"):
        list(copies.plans(keys))
