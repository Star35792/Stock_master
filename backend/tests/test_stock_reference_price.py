"""Pure turnover decay and synthetic warm releases. No source or user database calls."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import stock_reference_price as price
from scripts.research.stock_candles import Candle
from scripts.research.stock_path_indicators import Distribution, Observation
from tests import test_stock_session_returns as source

db = source.db
DAY, SYMBOL = date(2025, 2, 28), source.A
DAYS = sorted(d for i in range(140) if (d := DAY-timedelta(days=i)).weekday() < 5)
TIME = datetime(2025, 3, 1, tzinfo=UTC)
OBSERVED = "2025-02-28T07:30:00+00:00"
RECORD = price.ShareRow(D(10), D(2000), D(3000), D(20000), "eastmoney", OBSERVED, False)
PROOF = dict(symbol=SYMBOL, inputs_sha256="bars", missing_raw_id_dates=[])
VAL = [Path(name) / "research/valuation_history" for name in ("newer", "older")]


def candle(day, close, rate="5", actions=()):
    v = D(close)
    obs = Observation(
        day, v, D(100), v*100, None if rate is None else D(rate), distributions=actions,
    )
    return Candle(obs, v, v, v)


def test_successive_turnover_reduces_only_earlier_weights_and_normalizes_mass():
    prices = [F(100)]*98 + [F(10), F(20)]
    rates = [F(0)]*98 + [F(1, 2), F(1, 5)]
    with localcontext() as ctx:
        ctx.prec = 4
        reference = price._reference(prices, rates, D(15), {})
    assert reference["weight_mass"] == "0.6" and reference["residual_weight"] == "0.4"
    assert D(reference["reference_cny"]) == D("13.3333333333333333333333")
    assert reference["close_relative"] == "0.125"
    rates[-1] = F(1)
    assert price._reference(prices, rates, D(15), {})["reference_cny"] == "20"
    rates = [F(0)]*100
    assert price._reference(prices, rates, D(15), {})["reason"] == "zero_weight_mass"
    assert price._reference(prices[1:], rates[1:], D(15), {})["reason"] == "incomplete_window"


@pytest.mark.parametrize(("event", "after"), [
    (Distribution("cash_dividend", cash=D(1), source="s"), "9"),
    (Distribution("bonus_share", bonus=D(1), source="s"), "5"),
    (Distribution("transfer_share", transfer=D(3), source="s"), "2.50"),
    (Distribution("rights_issue", rights=D(1), price=D(6), source="s"), "8"),
])
def test_past_vwap_converted_into_the_final_price_scale(event, after):
    rows = [candle(d, "10" if i < 50 else after, actions=(event,) if i == 50 else ())
            for i, d in enumerate(DAYS)]
    r = price._diagnose(PROOF, rows, {}, "valuation_unpublished", TIME)
    assert r["adjustment_dates"] == [DAYS[50]]
    assert D(r["native"]["reference_cny"]) == D(after)
    assert r["native"]["close_relative"] == "0" and r["status"] == "partial"
    assert r["turnover_proxy"]["reason"] == "valuation_unpublished"
    assert r["turnover_proxy"]["gaps"] == {}


def test_disallowed_distribution_or_price_gap_blocks_both_even_with_full_last_turnover():
    rows = [candle(day, "10", "100") for day in DAYS]
    shares = {(SYMBOL, d): ("source", [RECORD]) for d in DAYS}
    rows[1] = candle(DAYS[1], "10", actions=(Distribution("split", split=D(2), source="s"),))
    rows[5] = Candle(Observation(DAYS[5], blocked="suspended"))
    result = price._diagnose(PROOF, rows, shares, None, TIME)
    for name in ("native", "turnover_proxy"):
        assert result[name]["gaps"] == {
            "ambiguous_distribution": [DAYS[1]], "suspended": [DAYS[5]],
        }
        assert result[name]["close_relative"] is None
    assert result["status"] == "blocked"


@pytest.mark.parametrize(("value", "reason"), [
    (None, "missing_turnover_pct"), (D("-1"), "invalid_turnover_pct"),
    (D("100.01"), "invalid_turnover_pct"), (D("NaN"), "invalid_turnover_pct"),
    (1.0, "invalid_turnover_pct"), (True, "invalid_turnover_pct"),
])
def test_native_turnover_units_and_domain(value, reason):
    assert price._turnover(D("5.125")) == F(41, 800)
    assert price._turnover(D(0)) == 0 and price._turnover(D(100)) == 1
    with pytest.raises(ValueError, match=reason):
        price._turnover(value)


@pytest.mark.parametrize(("change", "reason"), [
    ({"source": "other"}, "unexpected_valuation_source_or_scope"),
    ({"pit": True}, "unexpected_valuation_source_or_scope"),
    ({"close": D("10.0001")}, "valuation_close_mismatch"),
    ({"free": D("1999.9")}, "invalid_free_share_count_or_volume"),
    ({"free": D(99)}, "invalid_free_share_count_or_volume"),
    ({"free": D(3001)}, "invalid_free_share_count_or_volume"),
    ({"total": None}, "invalid_free_share_count_or_volume"),
    ({"float_cap": D("20000.01")}, "float_cap_mismatch"),
    ({"observed": "2025-02-28T07:29:59.999999+00:00"}, "invalid_observation_time"),
    ({"observed": "2025-02-28T08:00:00"}, "invalid_observation_time"),
    ({"observed": "2025-03-01T00:00:00.000001+00:00"}, "invalid_observation_time"),
    ({"observed": "2025-03-01T00:00:00.0000009+00:00"}, "invalid_observation_time"),
    ({"observed": "2025-02-28T07:30:00+00:00:00.123456"}, "invalid_observation_time"),
    ({"observed": "2025-02-28X07:30:00-00:00"}, "invalid_observation_time"),
    ({"observed": None}, "invalid_observation_time"),
])
def test_share_evidence_must_be_exact_settled_and_visible_to_the_audit(change, reason):
    good, stamp = price._proxy(DAY, D(10), 100, [RECORD], TIME)
    assert good == F(1, 20) and stamp == datetime.fromisoformat(OBSERVED)
    with pytest.raises(ValueError, match=reason):
        price._proxy(DAY, D(10), 100, [RECORD._replace(**change)], TIME)


@pytest.fixture
def warm(db, monkeypatch):
    db.execute("""
        DELETE FROM market.trading_calendar;
        INSERT INTO market.trading_calendar
          SELECT e, d, true, false, lag(d) OVER w, lead(d) OVER w
          FROM (SELECT d::DATE d FROM generate_series(
            DATE '2024-09-01', DATE '2025-03-04', INTERVAL 1 DAY) s(d) WHERE isodow(d)<=5)
          CROSS JOIN (VALUES ('SH'),('SZ')) ex(e) WINDOW w AS (PARTITION BY e ORDER BY d);
        DELETE FROM bars;
        ALTER TABLE bars ADD COLUMN turnover_rate DECIMAL(12,6);
        INSERT INTO bars
          SELECT 'base','000001.SZ','stock',trade_date,'none',10,11,9,10,100,1000,
                 'trusted',false,false,'a',row_number() OVER (ORDER BY trade_date),5
          FROM market.trading_calendar WHERE exchange='SZ';
        CREATE TABLE valuation AS SELECT 'older' layer, symbol, trade_date,
              close, 2000::DECIMAL(30,6) free_shares_a, 3000::DECIMAL(30,6) total_shares,
              20000::DECIMAL(30,6) float_market_cap, 'eastmoney' source_name,
              '2025-02-28T07:30:00+00:00' observed_at, false pit_verified FROM bars;
        CREATE OR REPLACE MACRO read_parquet(path, hive_partitioning:=true, union_by_name:=true)
          AS TABLE SELECT * EXCLUDE(layer) FROM (
            SELECT * FROM bars UNION ALL BY NAME SELECT * FROM valuation
          ) t WHERE layer=split_part(path,'/',1);
    """)
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    def parts(schema, table, tag):
        assert (schema, table, tag) == ("research", "valuation_history", "delta")
        return VAL

    monkeypatch.setattr(price.candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(price.candles, "WarmLayerStore", object)
    monkeypatch.setattr(price.candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(price.candles, "daily_bar_layers", lambda *args: source.LAYERS)
    monkeypatch.setattr(price, "WarmLayerStore", lambda: SimpleNamespace(table_globs=parts))
    monkeypatch.setattr(price.market, "valuation_layers", lambda store, tag: store.table_globs(
        "research", "valuation_history", tag,
    ))
    monkeypatch.setattr(price.market, "checked_release", lambda *args: "delta")
    return db, calls


def report():
    return price.read(DAY, [SYMBOL], "delta")


def test_release_alignment_actual_amount_not_close_and_cutoff(warm):
    db, calls = warm
    got = report()
    assert got["status"] == "ok" and got["start"] == DAYS[0]
    assert got["valuation_layers"] == ["newer", "older"]
    assert calls[0][1]["read_only"] and calls[1][0] == ":memory:" and len(calls) == 2
    assert got["research_only"] and not got["execution_eligible"] and not got["pit_verified"]
    assert got["results"][0]["turnover_proxy"]["observed_after_close"] is False
    db.execute("UPDATE bars SET amount=1050 WHERE trade_date > ?", [DAY])
    db.execute("UPDATE valuation SET close=14 WHERE trade_date > ?", [DAY])
    assert report() == got
    db.execute("UPDATE bars SET amount=1050 WHERE trade_date=?", [DAY])
    result, = report()["results"]
    assert result["inputs_sha256"] != got["results"][0]["inputs_sha256"]
    assert D(result["native"]["reference_cny"]) > 10
    assert result["native"]["close_relative"] == result["turnover_proxy"]["close_relative"]
    assert D(result["native"]["close_relative"]) < 0


def test_bad_latest_revision_and_duplicate_do_not_resurrect_an_older_observation(warm):
    db, _ = warm
    original, = report()["results"]
    db.execute("""INSERT INTO valuation SELECT * REPLACE ('newer' AS layer, 11 AS close)
                  FROM valuation WHERE trade_date=?""", [DAY])
    result, = report()["results"]
    assert result["status"] == "partial" and result["native"] == original["native"]
    assert result["inputs_sha256"] == original["inputs_sha256"]
    proxy = result["turnover_proxy"]
    assert proxy["gaps"] == {"valuation_close_mismatch": [DAY]}
    assert proxy["inputs_sha256"] != original["turnover_proxy"]["inputs_sha256"]
    db.execute("INSERT INTO valuation SELECT * FROM valuation WHERE layer='newer'")
    assert report()["results"][0]["turnover_proxy"]["gaps"] == {"duplicate_valuation": [DAY]}


def test_distinct_missing_days_never_spliced_and_late_observation_visible(warm):
    db, _ = warm
    db.execute("UPDATE bars SET turnover_rate=NULL WHERE trade_date=?", [DAYS[2]])
    db.execute("DELETE FROM valuation WHERE trade_date=?", [DAYS[3]])
    db.execute("UPDATE valuation SET observed_at='2025-02-28T21:00:00+00:00'")
    result, = report()["results"]
    assert result["status"] == "blocked"
    assert result["native"]["gaps"] == {"missing_turnover_pct": [DAYS[2]]}
    assert result["turnover_proxy"]["gaps"] == {"missing_valuation": [DAYS[3]]}
    assert result["turnover_proxy"]["observed_after_close"] is True


def test_stringified_turnover_invalidates_native_value_and_changes_evidence(warm):
    db, _ = warm
    original, = report()["results"]
    db.execute("ALTER TABLE bars ALTER COLUMN turnover_rate TYPE VARCHAR")
    modified, = report()["results"]
    assert modified["native"]["gaps"] == {"invalid_turnover_pct": DAYS}
    assert modified["inputs_sha256"] != original["inputs_sha256"]
    expected = original["turnover_proxy"]["reference_cny"]
    assert modified["turnover_proxy"]["reference_cny"] == expected


def test_undeclared_newer_directory_blocks_only_the_proxy(warm, monkeypatch, tmp_path):
    from scripts.research.valuation_inventory import valuation_layers
    from tests.test_valuation_inventory import ENTRY, WarmLayerStore, _layer

    store = WarmLayerStore(tmp_path)
    _layer(store, "base", [ENTRY])
    _layer(store, "delta", [], parent="base")
    monkeypatch.setattr(price, "WarmLayerStore", lambda: store)
    monkeypatch.setattr(price.market, "valuation_layers", valuation_layers)
    result, = report()["results"]
    assert result["status"] == "partial" and result["native"]["status"] == "ok"
    assert result["turnover_proxy"]["reason"] == "invalid_valuation_inventory"
    assert result["turnover_proxy"]["reference_cny"] is None


def test_absent_optional_turnover_column_and_short_history(warm):
    db, _ = warm
    db.execute("ALTER TABLE bars DROP COLUMN turnover_rate")
    result, = report()["results"]
    assert result["native"]["gaps"] == {"missing_turnover_pct": DAYS}
    assert result["turnover_proxy"]["status"] == "ok"
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date=?", [DAYS[0]])
    db.execute("DELETE FROM bars WHERE trade_date<=?", [DAYS[0]])
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[0]])
    got = report()
    assert got["calendar_shortfall"] == 1 and got["status"] == "blocked"
    assert got["results"][0]["turnover_proxy"]["reference_cny"] is None


def test_inventory_failure_is_not_a_missing_day_and_cli_stays_read_only(warm, monkeypatch, capsys):
    def invalid(*args):
        raise ValueError("private location")
    monkeypatch.setattr(price.market, "valuation_layers", invalid)
    assert price.main(["--as-of", str(DAY), "--symbol", SYMBOL]) == 0
    result, = json.loads(capsys.readouterr().out)["results"]
    assert result["native"]["status"] == "ok" and result["status"] == "partial"
    assert result["turnover_proxy"]["reason"] == "invalid_valuation_inventory"
    assert result["turnover_proxy"]["gaps"] == {}
    monkeypatch.setattr(price.candles, "WarmLayerStore", invalid)
    assert price.main(["--as-of", "2099-12-31", "--symbol", SYMBOL]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "session_not_settled"
    assert len(warm[1]) == 2


def test_busy_control_does_not_look_like_a_turnover_gap(monkeypatch, capsys):
    def busy(*args, **kwargs):
        raise duckdb.IOException("private location")
    monkeypatch.setattr(price.candles, "WarmLayerStore", object)
    monkeypatch.setattr(price.candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(price.candles, "daily_bar_layers", lambda *args: source.LAYERS)
    monkeypatch.setattr(price.candles, "duckdb", SimpleNamespace(connect=busy))
    assert price.main(["--as-of", str(DAY), "--symbol", SYMBOL]) == 1
    got = json.loads(capsys.readouterr().out)
    assert got["reason"] == "IOException" and got["results"] == []
