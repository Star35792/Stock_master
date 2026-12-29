"""Synthetic stock activity windows, including ties, missing executions and repricing."""

import json
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from itertools import pairwise, product
from types import SimpleNamespace

import pytest

from scripts.research import stock_activity as activity
from scripts.research.stock_candles import Candle
from scripts.research.stock_path_indicators import Distribution, Observation
from tests import test_stock_session_returns as source

db = source.db
DAYS, END = source.DAYS, source.END


def sample():
    return [
        Candle(
            Observation(day, D(101 if i == 60 else 100), D(100), D(10000)),
            D(100), D(102 if i <= 30 else 104), D(98),
        ) for i, day in enumerate(DAYS)
    ]


def fixed(day, price, shares):
    p = D(price)
    return Candle(Observation(day, p, D(shares), p*shares), p, p, p)


def test_sums_are_conditioned_on_the_same_days_amplitude():
    rows = sample()
    result = activity.measurements(rows)
    assert result["status"] == "ok"
    split = result["amplitude_60"]
    assert split["low_sum"] == "0" and split["high_sum"] == split["high_minus_low"] == "0.01"
    assert split["low_boundary_weight"] == {"numerator": 1, "denominator": 1}
    assert result["trade_size_20"]["required_dates"] == DAYS[-20:]
    assert result["trade_size_20"]["high_minus_low"] is None
    assert all(result[key]["value"] == "0" for key in ("apb_5", "apb_30", "mean_of_30_apb_5"))
    rows[0] = fixed(DAYS[0], 125, 100)
    updated = activity.measurements(rows)
    assert updated["amplitude_60"]["low_sum"] == "-0.2"
    assert updated["amplitude_60"]["high_minus_low"] == "0.21"


def test_fractional_tie_does_not_depend_on_date_order_or_rounded_rank():
    scores = [F(0)]*9 + [F(1)]*4 + [F(1)+F(1, 10**40)]*7
    changes = [F(0)]*9 + [F(i, 100) for i in range(4)] + [F(1, 100)]*7
    part = activity._split(scores, changes)
    assert part["boundary_sessions"] == 4
    assert part["low_boundary_weight"] == {"numerator": 1, "denominator": 4}
    assert part["low_sum"] == "0.015" and part["high_sum"] == "0.115"
    assert part["high_minus_low"] == "0.1"
    assert activity._split(scores[::-1], changes[::-1]) == part
    assert activity._split([F(1)]*20, changes)["blocker"] == "indistinguishable_activity"
    with pytest.raises(ValueError, match="size"):
        activity._split(scores, changes[:-1])


def test_full_width_shortfall_or_one_price_session_is_not_a_proxy_for_low_activity():
    rows = sample()
    rows[9] = fixed(DAYS[9], 100, 100)
    result = activity.measurements(rows)
    assert result["status"] == "partial"
    assert result["amplitude_60"]["blocker"] == "one_price_session"
    assert result["amplitude_60"]["one_price_dates"] == [DAYS[9]]
    for length in [1, 4, 5, 20, 29, 30, 33, 34, 58, 59, 60]:
        sample_result = activity.measurements(rows[-length:])
        assert sample_result["amplitude_60"]["calendar_shortfall"] == 61-length
        assert sample_result["trade_size_20"]["calendar_shortfall"] == max(0, 21-length)
        for key, n in [("apb_5", 5), ("apb_30", 30), ("mean_of_30_apb_5", 34),
                       ("mean_of_30_apb_30", 59)]:
            assert (sample_result[key]["value"] is not None) == (length >= n)


def test_daily_amount_equals_the_sum_of_trades_and_not_the_last_print():
    rows = [fixed(d, 100, 100) for d in DAYS]
    rows[-1] = fixed(END, 200, 400)
    with localcontext() as ctx:
        ctx.prec = 5
        result = activity.measurements(rows)
    short = result["apb_5"]
    assert D(short["mean_daily_vwap_cny"]) == 120
    assert D(short["period_vwap_cny"]) == 150
    expected = (D(120)/150).ln()
    assert abs(D(short["value"])-expected) < D("1e-23")
    assert abs(D(result["mean_of_30_apb_5"]["value"])-expected/30) < D("1e-25")
    assert D(result["apb_30"]["value"]) < 0
    assert abs(
        D(result["mean_of_30_apb_30"]["value"])-D(result["apb_30"]["value"])/30
    ) < D("1e-25")
    rows[-1] = fixed(END, 200, 50)
    assert D(activity.measurements(rows)["apb_5"]["value"]) > 0
    # One day's close rises, with no change to any traded total.
    assert activity.measurements(sample())["apb_5"]["value"] == "0"


def test_log_bias_survives_nearly_equal_vwaps():
    n = 10**16
    totals = [(n, 40*n)]*4 + [(n+1, 40*(n+1)+1)]
    simple, weighted, ratio = activity._prices(totals)
    log_ratio = activity._log(ratio)
    assert simple < weighted
    assert log_ratio < 0
    assert abs(log_ratio) < D("1e-28")
    assert activity._log(F(10**200+1, 10**200)) == D("1e-200")


@pytest.mark.parametrize(("period", "middle", "last"), [(5, 2300, 800), (30, 29609, 2639)])
def test_smoothing_reciprocal_ratios_cancels_exactly_before_rounding(period, middle, last):
    rows = [fixed(d, 100, middle) for d in DAYS[-(29+period):]]
    rows[0] = fixed(rows[0].row.day, 200, 2*middle)
    rows[-1] = fixed(END, 200, last)
    value = activity.measurements(rows)[f"mean_of_30_apb_{period}"]["value"]
    assert D(value) == 0


def test_impossible_trade_totals_do_not_enter_the_amplitude_sort():
    rows = sample()
    rows[2] = rows[2]._replace(row=replace(rows[2].row, volume=D(1), amount=D(100)))
    out = activity.measurements(rows)
    assert out["amplitude_60"]["invalid_trade_dates"] == [DAYS[2]]
    assert out["amplitude_60"]["blocker"] == "infeasible_trades"
    assert out["apb_30"]["blocker"] is None


@pytest.mark.parametrize(("name", "value"), [
    ("amount", D("10000.001")), ("amount", D("99000000")), ("amount", D("0.01")),
    ("volume", D("100.5")), ("amount", D("NaN")), ("volume", 100.0),
])
def test_invalid_shares_money_or_infeasible_extremes_block_vwap(name, value):
    rows = sample()
    rows[-1] = rows[-1]._replace(row=replace(rows[-1].row, **{name: value}))
    result = activity.measurements(rows)
    for key in ("apb_5", "apb_30", "mean_of_30_apb_5"):
        assert result[key]["invalid_trade_dates"] == [END]
        assert result[key]["value"] is None


def test_a_valid_ex_day_bridges_returns_but_vwap_segments_do_not_mix():
    rows = sample()
    event = Distribution("cash_dividend", cash=D(1), source="feed")
    rows[-5] = rows[-5]._replace(row=replace(rows[-5].row, distributions=(event,)))
    r = activity.measurements(rows)
    assert r["amplitude_60"]["blocker"] is None
    assert r["apb_5"]["value"] == "0"
    assert r["apb_30"]["scale_break_dates"] == [DAYS[-5]]
    assert r["mean_of_30_apb_5"]["value"] is None
    rows[-4] = rows[-4]._replace(row=replace(rows[-4].row, blocked="suspended"))
    blocked = activity.measurements(rows)
    assert blocked["status"] == "blocked"
    assert blocked["amplitude_60"]["missing_return_dates"] == DAYS[-4:-2]
    assert blocked["apb_5"]["invalid_trade_dates"] == [DAYS[-4]]


def test_pure_trade_size_split_only_uses_explicit_day_matched_counts():
    rows = sample()[-21:]
    counts = {day: 10 if i < 10 else 5 for i, day in enumerate(DAYS[-20:])}
    split = activity.split_by_trade_size(rows, counts)
    assert split["high_minus_low"] == "0.01"
    assert split["research_only"] and not split["execution_eligible"]
    assert activity.split_by_trade_size(rows, dict.fromkeys(counts, 10))["blocker"] == (
        "indistinguishable_activity"
    )
    with pytest.raises(ValueError, match="incomplete_trade_count_dates"):
        activity.split_by_trade_size(rows, {**counts, DAYS[0]: 3})
    with pytest.raises(ValueError, match="incomplete_trade_count_dates"):
        activity.split_by_trade_size(rows[1:], counts)
    for bad in [True, 0, -1, 5.0, 101, 2, 3]:
        with pytest.raises(ValueError, match="invalid_trade_count_or_amount"):
            activity.split_by_trade_size(rows, {**counts, END: bad})
    seed = rows[0]._replace(row=replace(rows[0].row, amount=D("0.01")))
    with pytest.raises(ValueError, match="incomplete_changes"):
        activity.split_by_trade_size([seed, *rows[1:]], counts)
    rows[1] = rows[1]._replace(row=replace(rows[1].row, blocked="suspended"))
    with pytest.raises(ValueError, match="incomplete_changes"):
        activity.split_by_trade_size(rows, counts)


@pytest.mark.parametrize(("opening", "close", "volume", "amount", "possible"), [
    ("100", "99", 3, "298.50", "298"),
    ("10", "10.02", 300, "3003.01", "3003.02"),
])
def test_two_execution_totals_require_an_exact_allocation(opening, close, volume, amount, possible):
    rows = sample()[-21:]
    counts = dict.fromkeys(DAYS[-20:], 5)
    o, c = D(opening), D(close)
    rows[-1] = Candle(Observation(END, c, D(volume), D(amount)), o, max(o, c), min(o, c))
    # A third, interior print is feasible, whereas two endpoint prints are not.
    assert activity.split_by_trade_size(rows, {**counts, END: 3})["blocker"] is None
    with pytest.raises(ValueError, match="unverified_minimum_print_count"):
        activity.split_by_trade_size(rows, {**counts, END: 2})
    rows[-1] = rows[-1]._replace(row=replace(rows[-1].row, amount=D(possible)))
    assert activity.split_by_trade_size(rows, {**counts, END: 2})["blocker"] is None


def test_all_trade_counts_for_every_small_execution_tape():
    """Each adjacent equal-price run can be split into any number of executions."""
    rows = sample()[-21:]
    counts = dict.fromkeys(DAYS[-20:], 5)
    checked = accepted = 0
    for shares in range(1, 6):
        minimum = {}
        for tape in product(range(1, 5), repeat=shares):
            key = tape[0], max(tape), min(tape), tape[-1], sum(tape)
            runs = 1 + sum(a != b for a, b in pairwise(tape))
            minimum[key] = min(runs, minimum.get(key, shares))
        for fields, least in minimum.items():
            o, h, low, c, amount = (D(p)/100 for p in fields)
            rows[-1] = Candle(Observation(END, c, D(shares), amount), o, h, low)
            for count in range(1, shares+1):
                checked += 1
                counts[END] = count
                if count >= least:
                    activity.split_by_trade_size(rows, counts)
                    accepted += 1
                else:
                    with pytest.raises(ValueError, match="invalid_trade_count|minimum_print"):
                        activity.split_by_trade_size(rows, counts)
    assert (checked, accepted) == (2058, 1188)


def test_in_memory_release_scope_no_future_input_and_no_counter_estimated(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(activity.candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(activity.candles, "WarmLayerStore", object)
    monkeypatch.setattr(activity.candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(activity.candles, "daily_bar_layers", lambda *args: source.LAYERS)

    def cli(day=END, code=source.A, expected=0):
        assert activity.main(["--as-of", str(day), "--symbol", code]) == expected
        return json.loads(capsys.readouterr().out)

    assert cli("2099-01-01", expected=1)["status"] == "blocked"
    assert cli(code="510300.SH", expected=1)["results"] == []
    assert not calls
    db.execute("UPDATE bars SET high=high+selected_raw_id%10")
    report = cli()
    assert report["status"] == "ok" and report["release"] == "delta"
    assert report["research_only"] and not report["trade_count_input_available"]
    assert not report["execution_eligible"] and not report["pit_verified"]
    assert report["results"][0]["trade_size_20"]["blocker"] == "trusted_trade_counts_unavailable"
    assert calls[0][1]["read_only"] and calls[1][0] == ":memory:" and len(calls) == 2
    db.execute("UPDATE bars SET amount=5 WHERE trade_date>?", [END])
    assert report == cli()
    db.execute("""INSERT INTO bars SELECT * REPLACE ('delta' AS layer, true AS is_suspect)
                  FROM bars WHERE symbol=? AND trade_date=?""", [source.A, END])
    change = cli(expected=1)["results"][0]
    assert change["inputs_sha256"] != report["results"][0]["inputs_sha256"]
    assert change["gaps"] == {"untrusted_bar": [str(END)]}
