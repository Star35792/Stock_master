from copy import deepcopy

import pytest

from scripts.ingest import collect_main_board_evidence as study
from scripts.research import audit_main_board_fills as audit


def fixture(gaps):
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, ex_post=True, version=audit.VERSION,
        replay_sha256=audit.ANCHOR, market_sha256="market", status_sha256="states",
        release="release", quotes_sha256="quotes", as_of="2026-12-28T19:33:00+00:00",
        coverage={"recent": {"trend": dict(
            completed=60, fills=853, inferred=578, unique=575, keys_sha256=study.KEYS,
            gaps=gaps, gaps_sha256=study.replay.digest(gaps), missing=len(gaps),
            counts=dict(matched=574-len(gaps), amount=1),
            weighted=dict(matched=577-len(gaps), amount=1, missing=len(gaps)),
        )}},
    )


def cases(monkeypatch):
    keys = [(f"{600000+i:06d}.SH", "2026-05-08") for i in range(518)]
    monkeypatch.setattr(study, "GAPS", study.replay.digest(keys))
    return keys


def test_groups_only_refetch_frozen_missing_exact_days_in_small_blocks(monkeypatch):
    keys = cases(monkeypatch)
    groups = study.groups(fixture(keys), fixture(keys[2:19]))
    assert [len(group) for group in groups] == [8, 8, 1]
    assert all(r.start == r.end and r.frequency == "d" for group in groups for r in group)
    assert [(r.symbol, str(r.end)) for group in groups for r in group] == keys[2:19]
    assert study.groups(fixture(keys), fixture([])) == []


@pytest.mark.parametrize("change", ["key", "quotes", "counts", "clock", "duplicate", "scope"])
def test_changed_or_expanded_requests_are_rejected(monkeypatch, change):
    keys = cases(monkeypatch)
    old = fixture(keys)
    new = fixture(keys[:1])
    if change == "key":
        new = fixture([("600999.SH", "2026-05-08")])
    elif change == "quotes":
        new["quotes_sha256"] = "other"
    elif change == "clock":
        new["as_of"] = "2026-12-28T19:32:00+00:00"
    elif change == "counts":
        new["coverage"]["recent"]["trend"]["missing"] = 2
    elif change == "duplicate":
        new = fixture(keys[:1]*2)
    else:
        new["research_only"] = False
    with pytest.raises(ValueError):
        study.groups(old, new)


def test_no_sdk_or_writes_on_dry_run_and_no_repeat_when_already_complete(monkeypatch):
    keys = cases(monkeypatch)
    frozen = fixture(keys)
    current = deepcopy(frozen)
    monkeypatch.setattr(study.risk, "read_archive", lambda *_: frozen)
    monkeypatch.setattr(audit, "path", lambda: None)
    monkeypatch.setattr(study, "observe", lambda: current)
    monkeypatch.setattr(study, "import_module", lambda _: pytest.fail("opened provider"))
    monkeypatch.setattr(study.writer, "_append_groups", lambda *_: pytest.fail("wrote receipts"))
    monkeypatch.setattr(study, "FILE", "not-read")
    monkeypatch.setattr(study.Path, "read_bytes", lambda _: b"fixture")
    assert study.run() == frozen
    current = fixture([])
    assert study.run(collect=True) == current


def test_changed_cutoff_history_blocks_writes(monkeypatch):
    old = fixture(cases(monkeypatch))
    monkeypatch.setattr(study, "observe", lambda **_: fixture([]))
    with pytest.raises(ValueError, match="original receipt"):
        study.verify_history(old)


@pytest.mark.parametrize("error", [True, False])
def test_recheck_prior_cutoff_even_if_collection_or_postcheck_fails(monkeypatch, error):
    frozen = fixture(cases(monkeypatch))
    monkeypatch.setattr(study.Path, "read_bytes", lambda _: b"fixture")
    monkeypatch.setattr(study.risk, "read_archive", lambda *_: frozen)
    monkeypatch.setattr(audit, "path", lambda: None)
    monkeypatch.setattr(study, "observe", lambda: frozen)
    monkeypatch.setattr(study, "import_module", lambda _: object())
    calls = []
    monkeypatch.setattr(study, "verify_history", lambda _: calls.append("verify"))

    def attempt(todo, sdk):
        calls.append("request")
        if error:
            raise RuntimeError("service failure")

    monkeypatch.setattr(study.writer, "_append_groups", attempt)
    with pytest.raises(RuntimeError, match="service" if error else "post-collection"):
        study.run(collect=True)
    assert calls == ["verify", "request", "verify"]
