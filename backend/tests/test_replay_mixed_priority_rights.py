"""Replay only a fixed set of interrupted accounts under the recorded priority rules."""

import gzip
import json
from hashlib import sha256

import pytest

from scripts.research import replay_mixed_priority_rights as extra
from tests.test_replay_mixed_breadth_rights import (
    case as fixture_case,
    current as fixture_current,
    encoded,
    proofs as fixture_proofs,
)

case, current, proofs = fixture_case, fixture_current, fixture_proofs
prior, strategy = extra.origin, extra.priority


@pytest.fixture
def locked(current, case, monkeypatch, tmp_path):
    h, _, panel = current
    data, b = case.result, prior.breadth
    # Exercise the production priority ledger while reducing the fixture to one control.
    for name in ("queues", "NAMES"):
        monkeypatch.setattr(strategy, name, getattr(b, name))
    monkeypatch.setattr(extra, "EXPECTED", prior.EXPECTED.copy())
    data.update(
        version=strategy.VERSION, plan=strategy.PLAN, rules=dict(
            version=strategy.VERSION, plan=strategy.PLAN, primary="first_combo",
            baseline="inc_combo", interval=60, control=prior.BODY,
            panel_sha256=b.trial.stock.digest(panel),
            counts_sha256=b.trial.stock.digest([(d, 0, 0) for d in h.days]),
            parents=strategy.PARENTS.copy(),
        ),
    )
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    packed = gzip.compress(raw, mtime=0)
    (tmp_path/"data"/"backtests"/extra.ORIGINAL).write_bytes(packed)
    monkeypatch.setattr(extra, "BODY", sha256(raw).hexdigest())
    monkeypatch.setattr(extra, "PACKED", sha256(packed).hexdigest())
    return current


def test_uses_registered_priority_archive_and_independent_twin(locked, monkeypatch):
    seen = []
    original = strategy.Book.step

    def check(book, market, candidates):
        seen.append(type(book))
        return original(book, market, candidates)

    monkeypatch.setattr(strategy.Book, "step", check)
    result = extra._run(*locked)
    assert seen and set(seen) == {strategy.Book}
    assert result["source_sha256"] == extra.BODY != prior.BODY
    assert result["research_only"] and result["affected"] == result["completed"] == 4
    assert result["rows_sha256"] == prior.replay.digest(encoded(result["rows"]))


@pytest.mark.parametrize("field", ["body", "width", "control", "parents", "targets"])
def test_refuse_rebinding_to_changed_inputs(locked, monkeypatch, field):
    if field == "body":
        monkeypatch.setattr(extra, "BODY", prior.BODY)
    elif field == "width":
        monkeypatch.setattr(prior.breadth, "counts", lambda _p: (1, 1))
    elif field == "control":
        monkeypatch.setattr(prior, "BODY", extra.BODY)
    elif field == "parents":
        monkeypatch.setattr(strategy, "PARENTS", {"first_combo": "old"})
    else:
        monkeypatch.setattr(extra, "EXPECTED", {})
    with pytest.raises(ValueError):
        extra._run(*locked)
