"""The registered set uses a separate control ledger and the original UTF-8 encoding."""

import gzip
import json
from copy import deepcopy
from hashlib import sha256

import pytest

from scripts.research import replay_mixed_breadth_rights as extension
from tests.test_replay_mixed_declined_rights import (
    case as source_case,
    encoded,
    proofs as proof_fixture,
)

proofs = proof_fixture
case = source_case
breadth, replay = extension.breadth, extension.replay


def test_wire_hash_requires_compact_unescaped_utf8_and_preserves_decimal_text():
    data = {"中": "1.20", "a": [1, 8]}
    raw = '{"a":[1,8],"中":"1.20"}'.encode()
    assert extension._canonical(data) == sha256(raw).hexdigest()
    assert extension._canonical(data) != replay.digest(data)
    assert extension._canonical({"中": "1.2", "a": [1, 8]}) != extension._canonical(data)
    with pytest.raises(ValueError):
        extension._canonical({"a": float("nan")})


@pytest.fixture
def current(case, monkeypatch, tmp_path):
    b = breadth
    data, h = case.result, case.h
    metadata = {"valid": True}
    marker = b.trial.stock.digest(metadata)
    width = [(d, 0, 0) for d in h.days]
    data.update(
        version=b.VERSION, plan=b.PLAN,
        rules=encoded(dict(
            version=b.VERSION, plan=b.PLAN, primary="inc_combo", interval=60,
            original=b.trial.BODY, factors=b.BODY, panel_sha256=marker, budget=b.second.DAILY,
            daily_counts=width, counts_sha256=b.trial.stock.digest(width),
        )),
    )
    monkeypatch.setattr(b, "PANEL", marker)
    monkeypatch.setattr(b, "NAMES", ("old",))
    # The second-round account uses blend only as its stable retention policy.
    monkeypatch.setattr(replay.first.ranks, "NAMES", ("old", "blend"))
    monkeypatch.setattr(b.trial, "_verify_shortlists", lambda *_: None)
    monkeypatch.setattr(extension, "EXPECTED", replay.EXPECTED.copy())
    pick = replay.first.ranks.queues()["old"][0]
    selected = {d: {"old": (pick,) if d == h.days[0] else ()} for d in h.days}
    monkeypatch.setattr(
        b, "queues", lambda rows, ids, funds, extra: {"old": b.second.Choices(extra["old"])},
    )
    generator = replay.venue.batches

    def stream(history, carried, *, start, distribution, extra_stocks):
        assert extra_stocks is selected
        yield from generator(history, carried, start=start, distribution=distribution)

    monkeypatch.setattr(replay.venue, "batches", stream)
    monkeypatch.chdir(tmp_path)
    path = tmp_path/"data"/"backtests"/extension.ORIGINAL
    path.parent.mkdir(parents=True)
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    packed = gzip.compress(raw, mtime=0)
    path.write_bytes(packed)
    monkeypatch.setattr(extension, "BODY", sha256(raw).hexdigest())
    monkeypatch.setattr(extension, "PACKED", sha256(packed).hexdigest())
    return h, selected, metadata


def test_control_and_derived_receive_same_close_then_verify_both_archives(current, case):
    original = deepcopy(case.result)
    result = extension._run(*current)
    assert result["completed"] == result["affected"] == 4 and result["changed_blocked"] == 0
    assert [r["window"] for r in result["rows"]] == [0, 0, 1, 1]
    assert all(r["outcome"]["declined"] == 1 for r in result["rows"])
    assert all(r["prefix_sha256"] and len(r["verified_declines"]) == 1 for r in result["rows"])
    assert result["rows_sha256"] == replay.digest(encoded(result["rows"]))
    assert result["source_sha256"] == extension.BODY and result["research_only"]
    assert case.result == original == extension.source()


@pytest.mark.parametrize("bad", ["bytes", "body", "count", "panel", "live_panel", "prior"])
def test_any_material_input_change_must_block(current, case, bad, monkeypatch):
    if bad == "bytes":
        monkeypatch.setattr(extension, "PACKED", "different")
    elif bad == "body":
        monkeypatch.setattr(extension, "BODY", "different")
    elif bad == "count":
        monkeypatch.setattr(extension, "EXPECTED", {})
    elif bad == "panel":
        current[2]["valid"] = False
    elif bad == "prior":
        case.result["windows"][0]["accounts"][0]["offset"] = 45
        monkeypatch.setattr(extension, "source", lambda: case.result)

    def progress(*_):
        if bad == "live_panel":
            current[2]["valid"] = False

    with pytest.raises(ValueError):
        extension._run(*current, progress=progress)


def test_partial_additional_source_cannot_use_first_round_queue():
    with pytest.raises(ValueError, match="incomplete stock panel"):
        replay._replay(None, [], None, {}, [], None, extra_stocks={})
