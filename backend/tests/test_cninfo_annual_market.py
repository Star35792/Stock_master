"""Other issuer dates and corrections are warnings, never overrides of an original."""

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.data_sources.cninfo_annual import Notice
from scripts.ingest import cninfo_annual_market as audit
from scripts.ingest.annual_issuer import Index

DAY = date(2023, 4, 28)
TARGET = ("000001.SZ", 2022)
INDEX = Index(*TARGET, DAY, None, "matched", "1234567890", 3, ())
ITEM = Notice(
    TARGET[0], "gssz0000001", INDEX.official_id, DAY, "2022年年度报告摘要", 2022, "summary", None,
)


def _check(*rows, index=INDEX):
    return audit._case(TARGET, index, tuple((row, 4) for row in rows))


@pytest.mark.parametrize(("change", "status"), [
    ({}, "same_summary_day"), (dict(year=2021), "no_typed_notice"),
    (dict(kind="full"), "full_only"), (dict(kind="other"), "no_typed_notice"),
    (dict(kind="different_security"), "no_typed_notice"),
    (dict(article="1234567891"), "same_day_other_id"),
    (dict(day=DAY-timedelta(days=1)), "earlier_filing"),
    (dict(day=DAY+timedelta(days=1)), "later_filing"),
])
def test_compare_requires_issuer_year_document_and_date(change, status):
    assert _check(replace(ITEM, **change))["status"] == status
    assert _check(ITEM, index=replace(INDEX, status="no_exchange"))["status"] == "no_exchange_pair"
    with pytest.raises(ValueError, match="issuer"):
        _check(replace(ITEM, symbol="000002.SZ"))


def test_same_day_ambiguity_and_later_changes_do_not_erase_the_initial_date():
    assert _check(ITEM, replace(ITEM, article="1234567892"))["status"] == "multiple_summaries"
    change = replace(ITEM, kind="revision", article="1234567893")
    assert _check(change, ITEM)["status"] == "contemporaneous_revision"
    later = replace(change, day=DAY+timedelta(days=10))
    end = replace(change, day=date(2024, 5, 1), article="1234567894")
    out = _check(later, end, ITEM)
    assert out["status"] == "same_summary_day" and out["exchange"] == DAY
    assert out["possible_new_revisions"] == [(later.day, later.article, 4)]
    changed = _check(later, ITEM, index=replace(INDEX, invalidated=later.day))
    assert not changed["possible_new_revisions"]
    assert INDEX.invalidated is None


def test_missing_code_is_separate_from_a_successful_empty_catalogue():
    market = SimpleNamespace(directory={TARGET: INDEX})
    unavailable = audit._compare(market, {}, dict(no_code=[TARGET[0]]))
    empty = audit._compare(market, {TARGET[0]: ()}, dict(no_code=[]))
    assert unavailable["coverage"] == {"no_code": 1} and unavailable["queried"] == 0
    assert empty["coverage"] == {"no_typed_notice": 1} and empty["queried"] == 1
    assert unavailable["comparison_sha256"] != empty["comparison_sha256"]


def test_indirect_revision_retains_identity_without_changing_issuer_status():
    change = replace(ITEM, kind="indirect_revision", article="1234567892")
    result = _check(ITEM, change)
    assert result["status"] == "same_summary_day" and not result["revisions"]
    assert not result["possible_new_revisions"]
    assert result["indirect_revisions"] == [(DAY, change.article, 4)]


def test_groups_share_one_catalogue_and_must_have_all_receipts(monkeypatch):
    calls = []
    market = SimpleNamespace(directory={TARGET: INDEX}, verify=lambda: calls.append("verify"))
    proof = dict(
        not_fetched=[], diagnostic_only=True, research_only=True, automatic_promotion=False,
        pit_verified=False, no_code=[], companies=1, archived_companies=1, quarantined={},
    )

    def fetch(cohort):
        calls.append(cohort)
        return {TARGET[0]: ((ITEM, 4),)}, proof

    monkeypatch.setattr(audit.source, "collect", fetch)
    out = audit.compare_many(dict(left=market, right=market))
    assert calls == ["verify", "verify", "all"]
    assert out["left"] == out["right"] and out["left"]["coverage"] == {"same_summary_day": 1}
    for k, v in (("not_fetched", ["other"]), ("archived_companies", 0),
                 ("no_code", [TARGET[0]]), ("pit_verified", True), ("research_only", False),
                 ("quarantined", {TARGET[0]: {"reason": "mixed_page_sizes"}}),
                 ("research_only", "false"), ("automatic_promotion", None)):
        original = proof[k]
        proof[k] = v
        with pytest.raises(ValueError, match="incomplete"):
            audit.compare(market)
        proof[k] = original


def test_projection_binds_the_original_separately_from_the_supplement(monkeypatch):
    later = replace(ITEM, day=date(2023, 5, 8), article="1234567892", kind="revision")
    source = {TARGET: INDEX}
    jobs = {TARGET[0]: ((ITEM, 4), (later, 6))}
    proof = dict(no_code=[], receipts_sha256=audit.RECEIPTS)
    monkeypatch.setattr(audit, "_catalogue", lambda cohort: (jobs, proof))
    comparison = audit._compare_directory(source, jobs, proof)["comparison_sha256"]
    change = [("000001.SZ/2022", None, later.day, ((later.day, later.article, 6),))]
    monkeypatch.setattr(audit, "COMPARISON", comparison)
    monkeypatch.setattr(audit, "SCREEN_BINDING", dict(
        comparison_sha256=comparison, changes_sha256=audit.store.digest(change),
    ))
    with pytest.raises(ValueError, match="screened directory"):
        audit.screened_directory(source)
    expected = {TARGET: replace(INDEX, invalidated=later.day)}
    monkeypatch.setattr(audit, "SCREENED_DIRECTORY", audit.issuer.signature(expected))
    revised, screen = audit.screened_directory(source)
    assert revised == expected and screen["updated"] == 1 and INDEX.invalidated is None
    assert screen["original_selection"] == audit.issuer.signature(source)
    with pytest.raises(TypeError):
        revised[TARGET] = INDEX
    with pytest.raises(ValueError, match="coverage"):
        audit.screened_directory(revised)
