"""One-date close distribution. Synthetic day records and in-memory releases only."""

import json
from decimal import Decimal as D, localcontext
from fractions import Fraction as F

import pytest

from scripts.research import stock_turnover_distribution as spread
from tests import test_stock_reference_price as source

db, warm = source.db, source.warm
A, B = source.SYMBOL, "600000.SH"
DAYS, DAY = source.DAYS[-60:], source.DAY


def report(*names):
    return spread.read(DAY, list(names or (A,)), "delta")


def mark(db, day, close):
    db.execute("UPDATE bars SET close=? WHERE trade_date=?", [close, day])
    db.execute("UPDATE valuation SET close=?, float_market_cap=? WHERE trade_date=?",
               [close, close*2000, day])


@pytest.mark.parametrize("sign", [-1, 1])
def test_weight_survival_direction_correction_and_non_excess_kurtosis(sign):
    # The old point keeps 0.5 * 0.8. Relative weights become 2/3 and 1/3.
    scores = [F(sign, 10)] + [F()]*59
    rates = [F(1, 2)] + [F()]*58 + [F(1, 5)]
    with localcontext() as ctx:
        ctx.prec = 2
        observed = spread._distribution(scores, rates)
    assert observed["status"] == "ok" and observed["positive_weight_days"] == 2
    assert (observed["weight_mass"], observed["residual_weight"]) == ("0.6", "0.4")
    assert abs(D(observed["arc"]) - sign*D(1)/15) < D("1e-25")
    assert abs(D(observed["vrc"]) - D(2)/885) < D("1e-26")
    assert abs(D(observed["src"]) + sign*(D(59)/120).sqrt()) < D("1e-24")
    assert D(observed["krc"]) == D(59)/40


@pytest.mark.parametrize("bad", [True, 0.3, F(-1, 100), F(101, 100)])
def test_only_valid_turnover_fractions_are_used(bad):
    r = spread._distribution([F()]*60, [bad]+[F(1)]*59)
    assert r["reason"] == "invalid_turnover_fraction" and r["arc"] is None


@pytest.mark.parametrize(("index", "value"), [
    (0, None), (0, True), (0, F(7, 6)), (0, F(1)), (58, 0.2), (59, F(1, 5)),
])
def test_relative_close_must_be_valid_even_when_weight_is_zero(index, value):
    scores = [F()]*60
    scores[index] = value
    r = spread._distribution(scores, [F(1)]*60)
    assert r["reason"] == "invalid_relative_close" and r["arc"] is None


def test_zero_mass_and_zero_dispersion_are_different(warm):
    db, _ = warm
    db.execute("UPDATE bars SET turnover_rate=0")
    data = report()["panels"][A]
    assert data["native"]["reason"] == "zero_weight_mass"
    assert data["native"]["arc"] is None and data["native"]["weight_mass"] == "0"
    proxy = data["turnover_proxy"]
    assert proxy["reason"] == "zero_dispersion" and proxy["positive_weight_days"] == 60
    assert proxy["arc"] == proxy["vrc"] == "0" and proxy["src"] is proxy["krc"] is None
    mark(db, DAYS[4], 11)
    db.execute("UPDATE bars SET turnover_rate=100 WHERE trade_date>=?", [DAYS[4]])
    newest = report()["panels"][A]
    assert newest["turnover_proxy"]["status"] == "ok"
    assert newest["native"]["status"] == "partial" and newest["native"]["arc"] == "0"
    assert newest["native"]["positive_weight_days"] == 1


def test_closes_use_last_price_not_vwap_and_do_not_consume_out_of_window_rows(warm):
    db, calls = warm
    mark(db, DAYS[0], 11)
    db.execute("UPDATE bars SET turnover_rate=0")
    db.execute("UPDATE bars SET turnover_rate=100 WHERE trade_date=?", [DAYS[0]])
    db.execute("UPDATE bars SET turnover_rate=50 WHERE trade_date=?", [DAY])
    data = report()
    assert calls[0][1]["read_only"] and len(calls) == 2 and calls[1][0] == ":memory:"
    assert data["status"] == "ok" and data["start"] == DAYS[0] and data["as_of"] == DAY
    assert data["layers"] == ["delta", "base"] and data["valuation_layers"] == ["newer", "older"]
    assert data["research_only"] and data["ex_post"] and not data["pit_verified"]
    assert not data["execution_eligible"] and data["inputs"][0]["proxy_late_dates"] == DAYS[:-1]
    native = data["panels"][A]["native"]
    assert native["arc"] == "-0.05" and native["src"] == "0"
    assert abs(D(native["krc"]) - D(59)/60) < D("1e-24")
    assert data["panels"][A]["turnover_proxy"]["arc"] != native["arc"]
    db.execute("UPDATE bars SET close=NULL WHERE trade_date NOT BETWEEN ? AND ?", [DAYS[0], DAY])
    db.execute("DELETE FROM valuation WHERE trade_date NOT BETWEEN ? AND ?", [DAYS[0], DAY])
    assert report() == data
    db.execute("UPDATE bars SET amount=1001, selected_raw_id=NULL WHERE trade_date=?", [DAY])
    updated = report()
    assert updated["inputs_sha256"] != data["inputs_sha256"] and updated["panels"] == data["panels"]
    assert updated["inputs"][0]["missing_raw_id_dates"] == [DAY]


def test_cash_distribution_is_neutral_in_both_price_scales(warm):
    db, _ = warm
    mark(db, DAY, 9)
    assert report()["status"] == "ok"
    db.execute("""INSERT INTO market.corporate_action
                  (symbol, ex_date, action_type, cash_dividend, source_name)
                  VALUES (?, ?, 'cash_dividend', 1, 's')""", [A, DAY])
    item = report()["panels"][A]
    for basis in ("native", "turnover_proxy"):
        assert item[basis]["reason"] == "zero_dispersion" and item[basis]["arc"] == "0"


def test_separate_gaps_never_spliced_and_no_shortcuts_at_full_turnover(warm):
    db, _ = warm
    db.execute("UPDATE bars SET turnover_rate=NULL WHERE trade_date=?", [DAYS[1]])
    db.execute("UPDATE bars SET turnover_rate=100 WHERE trade_date=?", [DAY])
    db.execute("DELETE FROM valuation WHERE trade_date=?", [DAYS[2]])
    r = report()
    assert r["status"] == "blocked"
    assert r["inputs"][0]["native_gaps"] == {"missing_turnover_pct": [DAYS[1]]}
    assert r["inputs"][0]["proxy_gaps"] == {"missing_valuation": [DAYS[2]]}
    assert r["panels"][A]["native"]["arc"] is r["panels"][A]["turnover_proxy"]["arc"] is None


def test_newer_bad_revision_and_bad_release_leave_native_intact(warm, monkeypatch):
    db, _ = warm
    mark(db, DAY, 11)
    before = report()
    assert before["status"] == "ok"
    assert before["panels"][A]["native"] == before["panels"][A]["turnover_proxy"]
    db.execute("""INSERT INTO valuation SELECT * REPLACE ('newer' AS layer, 4 AS close)
                  FROM valuation WHERE trade_date=?""", [DAY])
    after = report()
    assert after["inputs_sha256"] != before["inputs_sha256"]
    assert after["inputs"][0]["proxy_gaps"] == {"valuation_close_mismatch": [DAY]}
    assert after["status"] == "partial"
    assert after["panels"][A]["native"] == before["panels"][A]["native"]
    assert after["panels"][A]["turnover_proxy"]["status"] == "blocked"
    monkeypatch.setattr(spread.market, "valuation_layers", lambda *args: [])
    bad = report()
    assert bad["panels"][A]["turnover_proxy"]["reason"] == "valuation_unpublished"
    assert bad["inputs"][0]["proxy_gaps"] is None and bad["status"] == "partial"


def test_ambiguous_event_blocks_only_affected_stock(warm):
    db, _ = warm
    mark(db, DAYS[8], 9)
    db.execute("""
        INSERT INTO bars SELECT * REPLACE (
            '600000.SH' AS symbol, selected_raw_id+1000 AS selected_raw_id
        ) FROM bars;
        INSERT INTO valuation SELECT * REPLACE ('600000.SH' AS symbol) FROM valuation
    """)
    db.execute("""INSERT INTO market.corporate_action (symbol, ex_date, action_type, source_name)
                  VALUES (?, ?, 'split', 's')""", [A, DAYS[5]])
    data = report(B, A)
    assert data["status"] == "partial" and data["panels"][B] == report(B)["panels"][B]
    assert data["inputs"][0]["price_gaps"] == {"ambiguous_distribution": [DAYS[5]]}
    assert data["panels"][A]["status"] == "blocked" and data["panels"][B]["status"] == "ok"


def test_short_or_incomplete_price_history_prevents_an_observation(warm):
    db, _ = warm
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[1]])
    short = report()
    assert short["calendar_shortfall"] == 1 and short["status"] == "blocked"
    db.execute("DELETE FROM bars WHERE trade_date=?", [DAYS[3]])
    incomplete = report()
    assert incomplete["status"] == "blocked"
    assert list(incomplete["inputs"][0]["price_gaps"].values()) == [[DAYS[3]]]


def test_cli_requires_distinct_stocks_and_full_sessions(warm, capsys):
    db, calls = warm
    args = ["--as-of", str(DAY), "--symbol", A, "--release-tag", "delta"]
    assert spread.main(args+["--symbol", A]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "blocked" and not calls
    assert spread.main(args) == 0
    assert json.loads(capsys.readouterr().out)["panels"][A]["status"] == "partial"
    db.execute("UPDATE market.trading_calendar SET is_half_day=true WHERE trade_date=?", [DAY])
    assert spread.main(args) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "inconsistent_full_day_calendar"
