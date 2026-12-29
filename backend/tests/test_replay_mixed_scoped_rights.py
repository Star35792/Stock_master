"""Condition state at the strict interruption and the alternative must agree."""

import gzip
import json
from dataclasses import replace
from hashlib import sha256

import pytest

from scripts.research import replay_mixed_scoped_rights as extra
from tests.test_mixed_conditional_account import S, bar, launch, session
from tests.test_replay_mixed_breadth_rights import (
    case as fixture_case,
    current as fixture_current,
    encoded,
    proofs as fixture_proofs,
)

case, current, proofs = fixture_case, fixture_current, fixture_proofs
scope, prior = extra.scope, extra.origin


@pytest.fixture
def locked(current, case, monkeypatch, tmp_path):
    h, _, panel = current
    controls = prior.replay.first.settings(("old",))
    name = "inc_all_next"
    monkeypatch.setattr(scope, "NAMES", (name,))
    monkeypatch.setattr(
        prior.replay.first, "settings", lambda _: [replace(v, name=name) for v in controls],
    )

    def choices(*args):
        return {name: prior.breadth.queues(*args)["old"]}

    monkeypatch.setattr(scope, "queues", choices)
    monkeypatch.setattr(extra, "EXPECTED", prior.EXPECTED.copy())
    data = case.result
    data.update(
        version=scope.VERSION, plan=scope.PLAN, names=[name], rules=encoded(scope._rules(h, panel)),
    )
    for frame in (data["continuous"], *data["windows"]):
        for row in frame["accounts"]:
            row["name"] = name
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    packed = gzip.compress(raw, mtime=0)
    (tmp_path/"data"/"backtests"/extra.ORIGINAL).write_bytes(packed)
    monkeypatch.setattr(extra, "BODY", sha256(raw).hexdigest())
    monkeypatch.setattr(extra, "PACKED", sha256(packed).hexdigest())
    return current


def test_rights_start_with_a_matched_active_monitor_and_an_independent_strict_twin(locked):
    result = extra._run(*locked)
    assert result["source_sha256"] == extra.BODY != prior.BODY
    assert result["affected"] == result["completed"] == 4
    assert all(r["outcome"]["condition"]["scope"] == "all" for r in result["rows"])
    assert all(r["outcome"]["declined"] == 1 and r["prefix_sha256"] for r in result["rows"])
    assert result["rows_sha256"] == prior.replay.digest(encoded(result["rows"]))


@pytest.mark.parametrize("changed", ["contract", "watch", "queued", "journal", "counts"])
def test_price_state_matters_even_with_identical_financial_balances(locked, monkeypatch, changed):
    if changed == "contract":
        monkeypatch.setattr(scope, "PRICE_BODY", "new source")
    else:
        read = extra.Book.rights_prefix

        def drift(book):
            state = read(book)
            if isinstance(book.stocks, prior.replay.rights.Ledger):
                state[changed] = "changed"
            return state

        monkeypatch.setattr(extra.Book, "rights_prefix", drift)
    with pytest.raises(ValueError, match="changed settings|diverged"):
        extra._run(*locked)


def test_price_queue_and_anchor_are_part_of_the_snapshot_but_legacy_hashes_do_not_change():
    market = session()
    bar(market, 2, "9.00", low="9.00")
    book, _ = launch(market, "inc_all_next", 3, book=extra.Book)
    state = book.rights_prefix()
    assert dict(state["queued"])[S].trigger == dict(state["watch"])[S][1]
    assert state["scope"] == "all" and state["mode"] == "next"
    snapshot = prior.replay._prefix(book)
    book._queued.clear()
    assert prior.replay._prefix(book) != snapshot
    old, _ = launch(session(), "inc_combo", 3, book=extra.Book)
    saved, _ = launch(session(), "inc_combo", 3, book=scope.Book)
    assert old.rights_prefix() is None
    assert prior.replay._prefix(old) == prior.replay._prefix(saved)
