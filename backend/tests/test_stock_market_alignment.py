from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import TargetWeightSignal
from scripts.research import compare_stock_gate_effects as effects
from scripts.research.stock_market_alignment import MarketSeries, alignment, load_markets

DAYS = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(4))


@pytest.fixture
def sample():
    with duckdb.connect() as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.daily_bar AS
              SELECT '000300.SH' symbol, 'index' security_type, 'none' adjust_type,
                'trusted' quality_status, false is_suspect, false is_suspended,
                'test' source_name, i selected_raw_id, 100.0+i AS close,
                '2026-01-05'::DATE + (i-1)::INT trade_date FROM range(1, 5) a(i);
            CREATE TABLE panel AS
              SELECT trade_date, 0.10 AS ret_1d FROM control.market.daily_bar
              UNION ALL SELECT trade_date, NULL FROM control.market.daily_bar;
        """)
        yield con


def points(levels):
    return [
        SimpleNamespace(trade_date=d, total_equity=Decimal(x))
        for d, x in zip(DAYS, levels, strict=True)
    ]


def test_price_and_paired_stock_average_count_missing_without_zero_imputation(sample):
    markets = load_markets(sample, DAYS)
    price = markets["csi300"].summary()
    assert price["sources"] == {"test": 4}
    assert price["total"] == Decimal(104) / 101 - 1
    broad = markets["stock_mean"].summary()
    assert (broad["eligible"], broad["observed"], broad["missing"]) == (6, 3, 3)
    assert broad["total"] == Decimal("0.331")
    sample.execute("UPDATE control.market.daily_bar SET source_name='other'")
    again = load_markets(sample, DAYS)["csi300"].summary()
    assert again["levels_sha256"] == price["levels_sha256"]
    assert again["observations_sha256"] != price["observations_sha256"]


@pytest.mark.parametrize("bad", [
    "UPDATE control.market.daily_bar SET is_suspect=true",
    "UPDATE control.market.daily_bar SET selected_raw_id=NULL",
    "UPDATE control.market.daily_bar SET close=0",
    "INSERT INTO control.market.daily_bar SELECT * FROM control.market.daily_bar LIMIT 1",
    "DELETE FROM panel WHERE trade_date='2026-01-06'",
    "UPDATE panel SET ret_1d=NULL",
])
def test_incomplete_or_ambiguous_data_cannot_produce_a_comparison(sample, bad):
    sample.execute(bad)
    with pytest.raises(ValueError):
        load_markets(sample, DAYS)


def test_daily_beta_and_window_direction_use_previous_close_at_refit():
    market = MarketSeries(DAYS, tuple(map(Decimal, [100, 110, 99, 99])), {})
    windows = [SimpleNamespace(days=DAYS[:2]), SimpleNamespace(days=DAYS[2:])]
    report = alignment(points([100, 90, 99, 99]), windows, market)
    assert report["beta"] == report["correlation"] == -1
    assert report["observations"] == 3
    assert report["flat_market_days"] == 1
    assert report["opposite_days"] == report["opposite_windows"] == 2
    assert report["losses_in_up_windows"] == 1
    assert report["periods"][1]["anchor"] == DAYS[1]
    assert report["periods"][1]["market"] == Decimal("-0.1")
    assert report["periods"][1]["strategy"] == Decimal("0.1")
    assert report["up"]["mean_strategy"] == Decimal("-0.1")
    assert report["down"]["mean_strategy"] == Decimal("0.1")


def test_constant_series_and_mismatched_dates():
    m = MarketSeries(DAYS, (Decimal(1),) * 4, {})
    windows = [SimpleNamespace(days=DAYS)]
    nav = points([100, 100, 100, 100])
    row = alignment(nav, windows, m)
    assert row["beta"] is row["correlation"] is row["up"]["mean_strategy"] is None
    assert row["opposite_days"] == row["opposite_windows"] == 0
    with pytest.raises(ValueError, match="unpaired"):
        alignment(nav[1:], windows, m)
    with pytest.raises(ValueError, match="unpaired"):
        alignment(nav, [SimpleNamespace(days=DAYS[1:])], m)


def test_gate_comparisons_use_numeric_weights_and_only_settled_paired_windows():
    def summary(weight):
        targets = [TargetWeightSignal(DAYS[0], "A", Decimal(weight))]
        return dict(
            total=Decimal("0.1"), drawdown=Decimal("-0.05"), average_exposure=Decimal("0.3"),
            targets_sha256=effects.target_digest(targets), trades_sha256="t", equity_sha256="e",
            periods=[dict(start=DAYS[0], end=DAYS[-1], net_return=Decimal("0.1"))],
        )

    a, b = summary("0.0150"), summary("0.015")
    assert not effects.compare_reports(a, b)["targets_changed"]
    assert effects.compare_reports(a, summary("0.15"))["targets_changed"]
    assert effects.compare_reports(a, b)["ties"] == 1
    assert effects.compare_reports(a, {"blocked": "no fills"}) == {"blocked": [None, "no fills"]}
    b["periods"][0]["end"] = DAYS[2]
    with pytest.raises(ValueError, match="window boundaries"):
        effects.compare_reports(a, b)
