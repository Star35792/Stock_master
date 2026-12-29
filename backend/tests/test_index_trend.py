"""Single-session index filters checked against constant, ramp and impulse inputs."""

import json
from datetime import date
from decimal import Context, Decimal as D, Inexact, localcontext
from fractions import Fraction as F

import pytest

from scripts.research import index_trend as trend
from tests import test_index_distribution as source

market, db = source.market, source.db
DAYS, DAY, INDEX = source.DAYS, source.DAY, source.INDEX


def report(*, main=False):
    data = trend.read(DAY, [INDEX], main_market=main)
    assert data["research_only"] and data["diagnostic_only"]
    assert not data["pit_verified"] and not data["execution_eligible"]
    assert data["required_sessions"] == 60 and data["version"] == "index_trend_v1"
    return data["results"][0]


def test_linear_path_lags_are_from_the_past_and_hull_weights_favor_recent_closes(market):
    db, _ = market
    db.execute("UPDATE bars SET open=100, high=160, low=1, close=selected_raw_id-459 "
               "WHERE selected_raw_id>=559")
    with localcontext(prec=4) as ctx:
        ctx.traps[Inexact] = True
        row = report()
    assert row["status"] == "ok" and row["start"] == DAYS[-60]
    assert row["direction_20"]["values"] == dict(
        up=20, down=0, unchanged=0, net_steps=20, signed_runs=[20], squared_lengths=400,
    )
    assert row["low_lag_60"]["values"] == dict(
        alpha="0.05", previous_points="158", current_points="159",
        change_points="1", close_minus_line_points="0",
    )
    averages = row["delayed_averages"]
    for name, period, lag, level in [
        ("jaw", 13, 8, "145"), ("teeth", 8, 5, "150.5"), ("lips", 5, 3, "154"),
    ]:
        line = averages[name]
        assert line["values"] == dict(period=period, lag_sessions=lag, points=level)
        assert line["last_contributing_date"] == DAYS[-lag-1]
        assert line["window_start"] == DAYS[-period-lag]
    hull = row["hull_50"]
    assert hull["required_sessions"] == 59 and hull["window_start"] == DAYS[-59]
    with localcontext(Context(prec=48)):
        assert D(hull["values"]["current_points"]) == D(472)/3
        assert D(hull["values"]["prior_points"]) == D(463)/3
        assert D(hull["values"]["ratio"]) == D(472)/463


def test_flat_steps_separate_two_runs_in_the_same_direction():
    values = [10, 11, 12, 12, 13, 12, 11, 11, 12, 11] + [11]*11
    rows = [trend.prices.OHLC(v, v, v, v) for v in values]
    assert trend._runs(rows) == dict(
        up=4, down=3, unchanged=13, net_steps=1, signed_runs=[2, 1, -2, 1, -1],
        squared_lengths=11,
    )


def test_last_bar_impulse_changes_only_current_filters(market):
    db, _ = market
    source._constant(db)
    before = report()
    assert before["direction_20"]["values"]["squared_lengths"] == 0
    assert before["hull_50"]["values"]["ratio"] == "1"
    db.execute("UPDATE bars SET high=120, close=120 WHERE trade_date=?", [DAY])
    after = report()
    assert after["inputs_sha256"] != before["inputs_sha256"]
    assert before["delayed_averages"] == after["delayed_averages"]
    assert D(after["low_lag_60"]["values"]["change_points"]) == D("0.9875")
    assert after["hull_50"]["values"]["prior_points"] == "100"
    delta = F(20) * (F(4, 26) - F(2, 51)) / 4
    assert after["hull_50"]["values"]["current_points"] == trend._display(100+delta)


def test_nonpositive_filter_level_is_preserved_but_never_used_for_ratio(market):
    db, _ = market
    source._constant(db)
    db.execute("UPDATE bars SET low=1, close=1 WHERE trade_date>=?", [DAYS[-25]])
    data = report()
    assert data["status"] == "partial" and data["consecutive_prices"] == 60
    hull = data["hull_50"]["values"]
    assert hull["ratio"] is None and hull["ratio_blocker"] == "nonpositive_filtered_level"
    assert D(hull["current_points"]) < 0
    assert data["direction_20"]["values"]["unchanged"] == 20


@pytest.mark.parametrize("gap", [1, 8, 9, 13, 21, 22, 59, 60])
def test_no_filter_bridges_calendar_or_price_gaps(market, gap):
    db, _ = market
    day = DAYS[-gap]
    db.execute("UPDATE bars SET selected_raw_id=NULL WHERE trade_date=?", [day])
    data = report()
    assert data["gaps"] == {"untraceable_bar": [day]}
    assert data["consecutive_prices"] == gap-1
    assert data["status"] == ("blocked" if gap <= 8 else "partial")
    for part in (
        data["direction_20"], data["low_lag_60"], data["hull_50"],
        *data["delayed_averages"].values(),
    ):
        missing = part["required_sessions"] >= gap
        assert (part["values"] is None) == missing
        assert part["blocking_dates"] == ([day] if missing else [])
        assert part["consecutive_shortfall"] == max(0, part["required_sessions"]-gap+1)


def test_calendar_conflict_and_input_scope_are_observable(market):
    db, _ = market
    before = report()
    db.execute("""
        INSERT INTO bars SELECT * REPLACE (trade_date+1 AS trade_date) FROM bars
            WHERE selected_raw_id=618;
        UPDATE bars SET is_suspect=true WHERE selected_raw_id<=558
    """)
    assert report() == before
    db.execute("UPDATE market.trading_calendar SET previous_trade_date=trade_date-10 "
               "WHERE trade_date=?", [DAYS[-8]])
    data = report()
    assert data["status"] == "blocked" and data["gaps"] == {"calendar_conflict": [DAYS[-8]]}
    assert before["inputs_sha256"] != data["inputs_sha256"]


def test_validation_outcome_is_bound_into_the_digest(market):
    db, _ = market
    before = report()
    db.execute("ALTER TABLE bars ALTER COLUMN close TYPE VARCHAR")
    after = report()
    assert after["status"] == "blocked" and len(after["gaps"]["invalid_price"]) == 60
    assert after["inputs_sha256"] != before["inputs_sha256"]


def test_short_calendar_exposes_counts_without_changing_the_seed(market):
    db, _ = market
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[-59]])
    data = report()
    assert data["calendar_sessions_missing"] == 1 and data["consecutive_prices"] == 59
    assert data["low_lag_60"]["calendar_shortfall"] == 1
    assert data["low_lag_60"]["blocking_dates"] == []
    assert data["low_lag_60"]["values"] is None and data["hull_50"]["values"]


def test_cli_incompatible_origins_and_no_fallback(market, capsys):
    db, calls = market
    args = ["--as-of", str(DAY), "--symbol", INDEX]
    assert trend.main([*args, "--release-tag", "new"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["origin"] == "warm_release" and data["release"] == "new"
    assert calls[0][2]["read_only"] and not any("market.daily_bar" in call[0] for call in calls)
    db.execute("DELETE FROM market.daily_bar WHERE trade_date=?", [DAY])
    assert report(main=True)["status"] == "blocked"
    assert report()["status"] == "ok"
    with pytest.raises(SystemExit):
        trend.main([*args, "--main-market", "--release-tag", "new"])
    with pytest.raises(trend.prices.InputIssue):
        trend.read(date.max, [INDEX])
