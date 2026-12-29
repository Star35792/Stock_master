from copy import deepcopy
from types import SimpleNamespace

import pytest

from scripts.research import replay_mixed_policies as play


def study(tariff):
    w = dict(calendar_sha256="calendar", accounts=[
        dict(name=n, interval=k, value=1, execution_sha256="e", holdings_sha256="h")
        for n in play.NAMES for k in (20, 60) for _ in range(80)
    ])
    stage = dict(start="2021-01-18", end="2021-04-19", sessions=60, stock_universe="A")
    raw = dict(
        names=play.NAMES, continuous=w, windows=[deepcopy(w) for _ in range(6)], data="verified",
        issuer="cash", capital="50000", fill_version="price", book_version="book",
        metrics="v1", pairs_version="v2", intervals=(20, 60), offsets=tuple(range(0, 60, 3)),
        rules=play.rules({"universe": "main"}, tariff), batches=[stage], scale_witness="tick",
        costs=[m.contract() for m in play.strategy.BOOKS[tariff].tariffs],
        automatic_promotion=False,
    )
    original = dict(
        deepcopy(raw), version=play.reference.scope.VERSION, plan=play.reference.scope.PLAN,
    )
    for window in [original["continuous"], *original["windows"]]:
        for r in window["accounts"]:
            del r["execution_sha256"], r["holdings_sha256"]
    return raw, original


def test_same_predeclared_grid_two_explicit_cost_schedules():
    a, b = (play.rules({}, t) for t in ("legacy", "huaxin"))
    assert a != b and dict(a, tariff="huaxin") == b
    assert a["conditional"] is False and a["plan"] == "51af80f"
    assert a["primary"] == "round_turn_fee" and a["baseline"] == "inc_combo"
    assert a["review"] == 20 and a["interval"] == 60
    with pytest.raises(ValueError, match="brokerage"):
        play.run(tariff="other")


@pytest.mark.parametrize("schedule", ["legacy", "huaxin"])
def test_economic_twins_dont_touch_source_data(schedule):
    raw, archive = study(schedule)
    old = deepcopy(raw)
    play._verify(raw, archive, schedule)
    assert old == raw
    current = raw["continuous"]["accounts"][0]
    current["value"] = 2
    if schedule == "legacy":
        with pytest.raises(ValueError, match="historical"):
            play._verify(raw, archive, schedule)
    else:
        play._verify(raw, archive, schedule)


@pytest.mark.parametrize("key", ["stamp", "funding", "name", "trigger", "cost", "fills", "late"])
def test_changes_outside_the_main_strategy_and_first_window_are_detected(key):
    raw, archive = study("legacy")
    end = raw["windows"][-1]
    if key == "stamp":
        raw["batches"][0]["source"] = "drift"
    elif key == "funding":
        raw["capital"] = 60000
    elif key == "name":
        raw["names"] = raw["names"][:-1]
    elif key == "trigger":
        next(r for r in end["accounts"] if r["name"] == "turn_fee")["value"] = 2
    elif key == "cost":
        raw["costs"][0]["stock"]["minimum"] = "0"
    elif key == "fills":
        del end["accounts"][0]["execution_sha256"]
    else:
        end["calendar_sha256"] = "other"
    with pytest.raises(ValueError):
        play._verify(raw, archive, "legacy")


def test_before_and_after_daily_evidence_is_required(monkeypatch):
    h = SimpleNamespace(days=["t"])
    monkeypatch.setattr(play.panel, "evidence", lambda *_: {"validated": True})
    with pytest.raises(ValueError, match="unverified daily"):
        play._run(h, {}, {}, tariff="huaxin")
    monkeypatch.setattr(play.study, "replay", lambda *a, **k: {})
    seen = iter([{"validated": True}, {"validated": False}])
    monkeypatch.setattr(play.panel, "evidence", lambda *_: next(seen))
    with pytest.raises(ValueError, match="during replay"):
        play._run(h, {}, {"validated": True}, tariff="huaxin")
