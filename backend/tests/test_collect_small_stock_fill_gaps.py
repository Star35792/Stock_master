import json
from datetime import date
from hashlib import sha256

import pytest

from scripts.ingest import collect_small_stock_fill_gaps as collect

A = date(2026, 2, 2)
B = date(2026, 3, 10)
KEYS = [(f"{600001+i}.SH", A if i % 2 else B) for i in range(31)]


def source(monkeypatch):
    meta = dict(
        market_sha256="m", schedule_sha256="c", decisions_sha256="d", control_sha256="z",
        regular_sha256=collect.REGULAR, all_keys_sha256="k", status_sha256="s", release="r",
        regular_unique=198, as_of="2026-12-28T16:00:00+00:00",
    )
    before = dict(meta, regular_missing=[[s, str(d)] for s, d in KEYS])
    data = json.dumps(before).encode()
    monkeypatch.setattr(collect, "FROZEN", sha256(data).hexdigest())
    monkeypatch.setattr(collect, "GAPS", collect.replay.digest(KEYS))
    return data, before, dict(meta, regular_missing=KEYS[1:])


def test_scope_can_only_shrink_and_batches_are_single_day(monkeypatch):
    _, frozen, current = source(monkeypatch)
    groups = collect.groups(frozen, current)
    assert all(1 <= len(g) <= 8 and len({r.start for r in g}) == 1 for g in groups)
    assert all(r.start == r.end and r.frequency == "d" for g in groups for r in g)
    assert sorted((r.symbol, r.start) for g in groups for r in g) == KEYS[1:]
    for patch in (
        dict(regular_missing=KEYS+[KEYS[0]]), dict(regular_missing=[("600999.SH", A)]),
        dict(regular_sha256="other"), dict(control_sha256="changed"),
        dict(as_of="2026-12-28T15:59:59+00:00"),
    ):
        with pytest.raises(ValueError, match="scope"):
            collect.groups(frozen, current | patch)
    frozen["regular_missing"].pop()
    with pytest.raises(ValueError, match="scope"):
        collect.groups(frozen, current)


def test_read_only_by_default_and_always_recheck_before_and_after(monkeypatch):
    data, _, current = source(monkeypatch)
    events = []
    done = dict(current, regular_missing=[])
    results = iter([current, current, done, done, current, current])
    monkeypatch.setattr(collect.audit, "run", lambda *_: next(results))
    monkeypatch.setattr(collect, "import_module", lambda name: events.append(name))
    monkeypatch.setattr(
        collect.original, "_append_groups", lambda g, sdk: events.append(sum(map(len, g))),
    )
    assert collect.run(b"", b"", data) == current and not events
    with pytest.raises(ValueError, match="unrecognized"):
        collect.run(b"", b"", data+b" ", collect=True)
    assert collect.run(b"", b"", data, collect=True) == done
    assert events == ["baostock", 30]
    assert collect.run(b"", b"", data, collect=True) == done and len(events) == 2
    with pytest.raises(RuntimeError, match="incomplete"):
        collect.run(b"", b"", data, collect=True)
