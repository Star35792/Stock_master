"""Industry follow-up isolation and reconciliation, using synthetic close data only."""

import sys
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D

import pytest

from scripts.research import income_report as report, income_study as study
from tests.test_income_holdings import DAYS
from tests.test_income_study import _run

UNIQUE, PRIORITY = study.INDUSTRY.arms


@pytest.mark.parametrize("name", (UNIQUE, PRIORITY, study.HOLD))
@pytest.mark.parametrize("offset", (0, len(DAYS) - 1))
def test_integrated_industry_observer_preserves_accounting_and_empty_days(name, offset):
    book, row, note = _run(name, design=study.INDUSTRY, offset=offset)
    row, note = study.encoded((row, note))
    report._validate_note(row, note)
    report._validate_industry(row, note)
    risk = note["industry"]
    if offset:
        assert not book.holdings and risk["mean_industries"] is None
        assert risk["repeated_industry_days"] == risk["held_days"] == 0
        assert row["pending"] == (4 if name == UNIQUE else 8)
    else:
        assert len(book.holdings) == (4 if name == UNIQUE else 8)
        assert D(risk["mean_industries"]) == 4
        assert D(risk["mean_effective_industries"]) <= 4
        duplicate_days = 0 if name == UNIQUE else len(DAYS) - 1
        assert risk["repeated_industry_days"] == duplicate_days
        assert risk["redundant_stock_days"] == 4 * duplicate_days
    if name == study.HOLD:
        _, original_row, original_note = _run(name, offset=offset)
        assert row == study.encoded(original_row)
        assert {k: v for k, v in note.items() if k != "industry"} == study.encoded(original_note)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("held_days", 0),
        ("unknown_industry_days", 1),
        ("mean_industries", "3"),
        ("mean_effective_industries", "4.01"),
        ("repeated_industry_days", 1),
        ("redundant_stock_days", 1),
    ],
)
def test_invalid_industry_day_counts_and_effective_breadth_stop_reporting(key, value):
    _, row, note = _run(UNIQUE, design=study.INDUSTRY)
    note["industry"][key] = value
    with pytest.raises(ValueError, match="industry"):
        report._validate_industry(row, note)


def test_repeated_targets_cannot_be_relabelled_as_unique_even_when_totals_balance():
    _, row, note = _run(UNIQUE, design=study.INDUSTRY)
    row["audit"]["industry_first_targets"] -= 1
    row["audit"]["industry_repeat_targets"] = 1
    with pytest.raises(ValueError, match="targets"):
        report._validate_industry(row, note)
    with pytest.raises(ValueError, match="unregistered"):
        _run(UNIQUE, design=study.BREADTH)
    with pytest.raises(ValueError, match="unregistered"):
        _run(study.breadth.FULL, design=study.INDUSTRY)


def test_receipt_retains_only_new_control_fields_and_matches_interrupted_accounts():
    before = _run(study.HOLD)[2]
    current = _run(study.HOLD, design=study.INDUSTRY)[2]
    candidate = _run(PRIORITY, design=study.INDUSTRY)[2]
    base = dict(calendar_sha256="abc", notes=[before, None])
    group = dict(calendar_sha256="abc")
    notes = [current, None, candidate]
    group["notes"] = study._notes(deepcopy(notes), group, base, 2)
    assert group["notes"] == [current["industry"], None, candidate]
    assert study.restore_notes(group, base, 2) == notes
    assert "industry" not in before
    with pytest.raises(ValueError, match="calendar"):
        study.restore_notes(group, dict(base, calendar_sha256="other"), 2)
    group["notes"][1] = {}
    with pytest.raises(ValueError, match="interruption"):
        study.restore_notes(group, base, 2)
    before["risk"]["mean_count"] = D("6")
    with pytest.raises(ValueError, match="changed control"):
        study._notes(deepcopy(notes), group, base, 2)


def test_industry_scope_requires_reference_and_cannot_overwrite_other_study(tmp_path, monkeypatch):
    monkeypatch.setattr(study.audit, "FOLDER", tmp_path)
    stamp = "20261229-1653"
    first = study.contract()
    second = study.contract(study.INDUSTRY)
    assert len(study.INDUSTRY.settings) == 800
    assert set(second["names"]) == {*study.audit.CONTROL, UNIQUE, PRIORITY}
    assert second["control_notes_sha256"] == study.BREADTH_REFERENCE[1]
    assert first["names"] != second["names"] and "control_notes_sha256" not in first
    assert study.receipt_path(stamp) != study.receipt_path(stamp, study.INDUSTRY)
    with pytest.raises(FileNotFoundError):
        study.control_notes(study.INDUSTRY)
    with pytest.raises(ValueError, match="storage"):
        study.store(stamp, {"contract": second})
    with pytest.raises(ValueError, match="contract"):
        report.restore({"contract": second | {"control_notes_sha256": "0" * 64}})
    for fake in (replace(study.INDUSTRY, label="../bad"), replace(study.INDUSTRY, arms=(UNIQUE,))):
        with pytest.raises(ValueError, match="unknown"):
            study.receipt_path(stamp, fake)
    monkeypatch.setattr(study, "INDUSTRY", replace(study.INDUSTRY, limit=4))
    with pytest.raises(ValueError, match="too large"):
        study.store(stamp, {"contract": second}, study.INDUSTRY)
    assert not list(tmp_path.iterdir())


def test_industry_table_command_is_explicit_and_never_merges_the_two_studies(monkeypatch, capsys):
    def read(stamp, key, design):
        assert design is study.INDUSTRY and key == "a" * 64
        return {"contract": study.contract(design)}

    def summarize(receipt):
        assert receipt["contract"]["plan"] == study.INDUSTRY.plan
        return dict(
            decisions={UNIQUE: False, PRIORITY: False},
            body_sha256="b" * 64,
            levels=[[]],
            contrasts=[],
        )

    monkeypatch.setattr(study, "read", read)
    monkeypatch.setattr(report, "summarize", summarize)
    monkeypatch.setattr(
        sys,
        "argv",
        ["income_report", "--industry", "--read", "20261229-1653", "a" * 64, "--tables"],
    )
    report.main()
    text = capsys.readouterr().out
    assert "I 未通过" in text and "有效行业数" in text and "D3" not in text
    assert text.encode("gbk").decode("gbk") == text
