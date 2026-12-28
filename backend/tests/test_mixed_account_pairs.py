"""Matched outcomes, missing paths and independent date/fee dimensions."""

import json
from decimal import Decimal as D, localcontext
from itertools import product

import pytest

from scripts.research import mixed_account_pairs as p

NAMES = ("old", "blend")


def _rows(names=NAMES):
    return [
        dict(
            name=name, interval=cadence, supplemental=extra, stress=stress, offset=i,
            total=D("0.10") if name == "old" else D("0.20"),
            drawdown="-0.20" if name == "old" else "-0.10", sharpe="0.4",
        )
        for name, cadence, extra, stress, i in product(
            names, (20, 60), (False, True), (False, True), range(0, 60, 3),
        )
    ]


def _select(table, name="blend", interval=20, supplemental=False, stress=False, **criteria):
    keys = dict(name=name, interval=interval, supplemental=supplemental, stress=stress, **criteria)
    row, = [r for r in table if all(r[k] == v for k, v in keys.items())]
    return row


def _pair(report, old_interval=20, common_fees=False, **keys):
    return _select(report["pairs"], old_interval=old_interval, common_fees=common_fees, **keys)


def _block(row, reason="missing terms"):
    for attr in ("total", "drawdown", "sharpe"):
        del row[attr]
    row["blocked"] = reason


def test_complete_grid_has_distinct_benchmarks_and_stable_flat_tables():
    names = ("blend", "old", "fund")
    rows = _rows(names)
    r = p.describe(rows, names=names)
    assert r["research_only"] and not r["automatic_promotion"] and r["plan"] == "b646b48"
    assert r["required_double"] == 11 and r["offsets"] == list(range(0, 60, 3))
    assert not r["blocks"] and len(r["groups"]) == 24
    assert len(r["pairs"]) == (2*3+1)*2*2*2
    assert {(x["name"], x["interval"], x["old_interval"]) for x in r["pairs"]} == {
        ("old", 20, 60), ("fund", 20, 20), ("fund", 20, 60), ("fund", 60, 60),
        ("blend", 20, 20), ("blend", 20, 60), ("blend", 60, 60),
    }
    zero = _pair(r, name="old", old_interval=60)
    assert zero["paired"] == 20 and zero["median_total_delta"] == 0
    assert zero["median_drawdown_delta"] == zero["double"] == 0
    assert not zero["at_least_11"] and zero["tail_ok"]
    for row in rows:
        row["ignored"] = "unused"
    encoded = json.dumps(rows, default=str)
    again = p.describe(list(reversed(json.loads(encoded))), names=list(reversed(names)))
    assert json.dumps(r, default=str) == json.dumps(again, default=str)
    assert all(not isinstance(v, (list, dict)) for row in r["pairs"] for v in row.values())


@pytest.mark.parametrize("completed", [0, 10, 11, 20])
def test_eligibility_count_stays_eleven_of_twenty_despite_blocked_paths(completed):
    rows = _rows()
    for i in p.OFFSETS[completed:]:
        _block(_select(rows, offset=i), "suspended")
    r = p.describe(rows, names=NAMES)
    pair = _pair(r)
    assert pair["paired"] == pair["double"] == completed
    assert pair["at_least_11"] is (completed >= 11)
    assert _pair(r, common_fees=True, stress=True)["paired"] == completed
    assert _pair(r, stress=True)["paired"] == _pair(r, supplemental=True)["paired"] == 20
    group = _select(r["groups"])
    assert group["complete"] == completed and group["blocked"] == 20-completed
    if not completed:
        assert group["median_total"] is group["worst_drawdown_offset"] is None
        assert pair["tail_ok"] is pair["median_total_delta"] is pair["old_worst_drawdown"] is None
        assert pair["paired_offsets"] == ""


def test_paired_medians_only_use_exact_intersection_and_signed_drawdown():
    rows = _rows()
    for i in p.OFFSETS[3:]:
        _block(_select(rows, name="old", offset=i), "rights")
        _select(rows, offset=i).update(total="-0.98", drawdown="-0.99")
    for i, a, b, d, e in [
        (0, "0.2", "0.8", "-0.4", "-0.2"),
        (3, "0.3", "0.1", "-0.3", "-0.5"),
        (6, "0.9", "0.2", "-0.1", "-0.2"),
    ]:
        _select(rows, offset=i).update(total=a, drawdown=d)
        _select(rows, name="old", offset=i).update(total=b, drawdown=e)
    r = p.describe(rows, names=NAMES)
    group = _select(r["groups"])
    assert group["median_total"] == D("-0.98") and group["worst_total_offset"] == 9
    assert group["worst_drawdown"] == D("-0.99") and group["worst_drawdown_offset"] == 9
    pair = _pair(r)
    assert pair["paired_offsets"] == "0,3,6"
    assert pair["median_total"] == D("0.3") and pair["old_median_total"] == D("0.2")
    assert pair["median_total_delta"] == D("0.2") and pair["median_drawdown_delta"] == D("0.1")
    assert pair["worst_drawdown"] == D("-0.4") and pair["old_worst_drawdown"] == D("-0.5")
    assert pair["tail_ok"]
    assert pair["better_total"] == pair["better_drawdown"] == pair["double"] == 2
    assert _select(r["blocks"], name="old", reason="rights")["count"] == 17


def test_joint_intersection_is_four_complete_paths_with_the_same_actual_start():
    rows = _rows()
    _block(_select(rows, name="old", interval=60, offset=0))
    _block(_select(rows, stress=True, offset=3))
    _block(_select(rows, name="old", interval=60, stress=True, offset=6))
    _block(_select(rows, offset=9))
    _select(rows, offset=3).update(drawdown="-0.86")
    _select(rows, name="old", interval=60, stress=True, offset=57).update(drawdown="-0.7")
    r = p.describe(rows, names=NAMES)
    base = _pair(r, old_interval=60)
    stress = _pair(r, old_interval=60, stress=True)
    assert base["paired"] == stress["paired"] == 18
    assert base["paired_offsets"].startswith("3,6,12,")
    assert stress["paired_offsets"].startswith("0,9,12,")
    assert not base["tail_ok"] and base["double"] == 17
    assert _pair(r)["paired"] == 19
    expected = ",".join(map(str, range(12, 60, 3)))
    for heavy in (False, True):
        joint = _pair(r, old_interval=60, stress=heavy, common_fees=True)
        assert joint["paired"] == joint["double"] == 16
        assert joint["paired_offsets"] == expected and joint["tail_ok"]
        other = _pair(r, old_interval=60, stress=heavy, common_fees=True, supplemental=True)
        assert other["paired"] == 20
    stressed = _pair(r, old_interval=60, common_fees=True, stress=True)
    assert stressed["old_worst_drawdown"] == D("-0.7")


def test_pure_cash_retains_zero_return_but_never_gets_a_fabricated_sharpe():
    rows = _rows()
    for i in p.OFFSETS:
        _select(rows, offset=i).update(total="0", drawdown="0", sharpe=None)
    _block(_select(rows, offset=0), "delisted")
    _block(_select(rows, offset=3), "no quote")
    _block(_select(rows, offset=6), "delisted")
    r = p.describe(rows, names=NAMES)
    assert [(b["reason"], b["count"]) for b in r["blocks"]] == [("delisted", 2), ("no quote", 1)]
    cash = _select(r["groups"])
    assert cash["complete"] == 17 and cash["worst_total"] == cash["sharpe_count"] == 0
    assert cash["median_sharpe"] is cash["worst_sharpe"] is cash["worst_sharpe_offset"] is None
    pair = _pair(r)
    assert pair["paired"] == pair["better_drawdown"] == 17
    assert pair["double"] == pair["better_total"] == 0


def test_even_median_and_strict_last_decimal_improvement_under_small_caller_precision():
    rows = _rows()
    for i in p.OFFSETS:
        _select(rows, offset=i).update(
            total="0.1000000000000000000000000001" if i < 30 else "0.1000000000000000000000000002",
            drawdown="-0.1999999999999999999999999999", sharpe="2E-7",
        )
    with localcontext(prec=4):
        r = p.describe(rows, names=NAMES)
    pair = _pair(r)
    assert pair["median_total_delta"] == D("1.5e-28")
    assert pair["median_drawdown_delta"] == D("1e-28") and pair["double"] == 20
    assert _select(r["groups"])["median_sharpe"] == D("2e-7")


@pytest.mark.parametrize("invalid", [
    {"interval": "20"}, {"interval": 40}, {"offset": False}, {"offset": 20},
    {"offset": -3}, {"offset": 60}, {"name": "unknown"}, {"stress": 0},
    {"supplemental": 1}, {"blocked": " "}, {"blocked": "with successful metrics"},
    {"total": "NaN"}, {"total": "1_200"}, {"total": 0.1}, {"total": "-1"},
    {"drawdown": "0.01"}, {"drawdown": "-1"}, {"sharpe": D("Infinity")},
    {"total": "-0.4", "drawdown": "-0.1"}, {"sharpe": None},
])
def test_invalid_records_do_not_silently_enter_denominator(invalid):
    rows = _rows()
    rows[0].update(invalid)
    with pytest.raises(ValueError):
        p.describe(rows, names=NAMES)


def test_duplicates_missing_accounts_and_name_collisions():
    rows = _rows()
    for names in ("old", ["blend"], ["old", "old"], ["old", " "], ["old", 1]):
        with pytest.raises(ValueError, match="unique account"):
            p.describe(rows, names=names)
    with pytest.raises(ValueError, match="incomplete"):
        p.describe(rows[:-1], names=NAMES)
    with pytest.raises(ValueError, match="duplicate"):
        p.describe(rows[:-1]+[rows[0]], names=NAMES)
    del rows[0]["sharpe"]
    with pytest.raises(ValueError, match="missing"):
        p.describe(rows, names=NAMES)
