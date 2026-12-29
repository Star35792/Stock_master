from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_breadth as exp
from tests.test_replay_mixed_followups import inputs


def panel(*returns):
    return {
        s: Row(
            symbol=s, industry=exp.funds.INDUSTRIES[s], momentum=D(x), z=D(x),
            volatility=D(".02") if i == 0 else D(".005"),
        )
        for i, (s, x) in enumerate(zip(exp.funds.INDUSTRIES, returns, strict=False))
    }


@pytest.mark.parametrize("mode", ["core", "inc"])
def test_two_of_four_counts_flat_and_negative_but_only_scales_funds(mode):
    rows, ids, _, extra = inputs()
    data = panel("1", "2", "0", "-3")
    a, b, *_ = data
    assert exp.counts(data) == (4, 2)
    original = exp.trial.queues(rows, ids, data, extra)
    result = exp.queues(rows, ids, data, extra)
    assert tuple(result) == exp.NAMES
    for name in ("old", "core", "income"):
        assert original[name] == result[name]
    assert result["risk_core"] == exp.second.queues(rows, ids, data)["risk_core"]
    assert result["inc_stocks"].picks == extra["income"]
    before = result["core" if mode == "core" else "income"]
    width = result[mode+"_breadth"]
    v = result["risk_core" if mode == "core" else "inc_risk"]
    joint = result[mode+"_combo"]
    assert width.picks == v.picks == joint.picks == before.picks
    assert [p.symbol for p in joint.picks[-2:]] == [b, a]
    assert v.multipliers == {a: D(".5"), b: D(1)}
    assert width.multipliers == {a: D(".5"), b: D(".5")}
    assert joint.multipliers == {a: D(".25"), b: D(".5")}


@pytest.mark.parametrize("items", [(), ("-1", "0"), ("2", "1")])
def test_no_funds_or_all_positive_reduces_to_original_risk_rule(items):
    rows, ids, _, extra = inputs()
    result = exp.queues(rows, ids, panel(*items), extra)
    assert result["core_combo"] == result["risk_core"]
    assert result["inc_combo"] == result["inc_risk"]
    assert all(v == 1 for v in result["inc_breadth"].multipliers.values())
    if not items or items[0] == "-1":
        assert result["core_combo"].picks == result["old"].picks
        assert result["inc_combo"].picks == result["inc_stocks"].picks


def test_each_day_is_independent_of_future_coverage_and_stock_affordability():
    rows, ids, _, extra = inputs()
    initial = panel("1", "0", "-1", "-3")
    first = exp.queues(rows, ids, initial, extra)
    extra["income"] = ()
    updated = exp.queues(rows, ids, initial, extra)
    assert updated["inc_combo"].multipliers == first["inc_combo"].multipliers
    later = exp.queues(rows, ids, panel("1"), extra)
    assert list(later["inc_combo"].multipliers.values()) == [D(".5")]
    assert list(first["inc_combo"].multipliers.values()) == [D(".125")]


def test_unknown_funds_and_zero_volatility_are_not_silent_denominator_changes():
    rows, ids, _, extra = inputs()
    unknown = panel("1")
    fund = unknown.pop(next(iter(unknown)))
    fund.symbol = "599999.SH"
    with pytest.raises(ValueError, match="unknown fund"):
        exp.queues(rows, ids, {fund.symbol: fund}, extra)
    data = panel("0")
    next(iter(data.values())).volatility = D(0)
    with pytest.raises(ValueError, match="volatility"):
        exp.queues(rows, ids, data, extra)


def test_packed_and_plain_control_integrity_are_checked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path/"data"/"backtests"/exp.THIRD
    path.parent.mkdir(parents=True)
    blob = exp.gzip.compress(b"{}")
    path.write_bytes(blob)
    with pytest.raises(ValueError, match="archive"):
        exp.third_control()
    monkeypatch.setattr(exp, "PACKED", exp.sha256(blob).hexdigest())
    with pytest.raises(ValueError, match="contents"):
        exp.third_control()


def test_reject_drift_in_one_risk_or_income_path_including_last_reset():
    names = ("old", "core", "risk_core", "income")
    rows = [dict(name=k.name, interval=k.interval, offset=k.offset, held_sha256="ok")
            for k in exp.trial.study.settings(names)]
    w = dict(calendar_sha256="ok", accounts=rows)
    fields = ("data", "issuer", "capital", "fill_version", "book_version", "costs",
              "metrics", "pairs_version", "intervals", "offsets")
    original = dict(**dict.fromkeys(fields), continuous=w,
                    windows=[deepcopy(w) for _ in range(6)])
    exp.check(original, original, original)
    for n in names:
        altered = deepcopy(original)
        next(x for x in altered["windows"][-1]["accounts"] if x["name"] == n)["held_sha256"] = "no"
        with pytest.raises(ValueError, match=n):
            exp.check(altered, original, original)
