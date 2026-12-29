"""Complete and broken two-source turnover panels, using only in-memory market fixtures."""

import json
from decimal import Decimal as D, localcontext
from fractions import Fraction as F

import pytest

from scripts.research import stock_peer_turnover as peer
from tests import test_stock_reference_price as source

db, warm = source.db, source.warm
A, B = source.SYMBOL, "600000.SH"
DAYS, DAY = source.DAYS[-22:], source.DAY


@pytest.fixture
def sample(warm):
    db, calls = warm
    db.execute("""
        UPDATE bars SET open=9, low=8;
        INSERT INTO bars SELECT * REPLACE (
            '600000.SH' AS symbol, selected_raw_id+1000 AS selected_raw_id
        ) FROM bars;
        INSERT INTO valuation SELECT * REPLACE ('600000.SH' AS symbol) FROM valuation
    """)
    return db, calls


def report():
    return peer.read(DAY, [B, A], "delta")


def test_signed_mean_uses_daily_peer_sign_before_time_averaging():
    shifts = {A: [F(0), F(-1, 10)]*10, B: [F(0)]*20, "C": [F(0), F(1, 10)]*10}
    returns = {s: [F(1, 10), F(-1, 5)]*10 for s in shifts}
    result = peer._summaries(shifts, returns)
    a, b, c = result["results"]
    assert [r["mean_return"] for r in (a, b, c)] == ["-0.05"]*3
    assert [r["signed_mean"] for r in (a, b, c)] == ["0.1", "0", "-0.1"]
    assert [r["last_sign"] for r in (a, b, c)] == [-1, 0, 1]
    assert (a["below"], a["above"], a["equal"]) == (10, 0, 10)


def test_native_percent_and_share_fraction_are_distinct_and_do_not_leak_into_overnight(sample):
    db, calls = sample
    original = report()
    assert original["start"] == DAYS[0] and original["status"] == "ok"
    assert original["inputs"][0]["proxy_late_dates"] == DAYS[:-1]
    assert original["layers"] == ["delta", "base"] and original["valuation_layers"] == [
        "newer", "older",
    ]
    assert original["research_only"] and original["ex_post"] and not original["pit_verified"]
    assert not original["execution_eligible"]
    assert len(calls) == 2 and calls[0][1]["read_only"] and calls[1][0] == ":memory:"
    db.execute("UPDATE bars SET turnover_rate=6 WHERE symbol=? AND trade_date=?", [A, DAY])
    db.execute("UPDATE valuation SET free_shares_a=1000, float_market_cap=10000 "
               "WHERE symbol=? AND trade_date=?", [B, DAY])
    with localcontext(prec=4):
        updated = report()
    assert updated["inputs_sha256"] != original["inputs_sha256"]
    for key, sign, delta in (("native", 1, "0.01"), ("turnover_proxy", -1, "0.05")):
        panel = updated["panels"][key]
        component = panel["daytime"]
        a, b = component["results"]
        assert component["first_target"] == DAYS[2] and component["last_turnover_date"] == DAY
        assert a["last_sign"] == sign == -b["last_sign"]
        assert a["equal"] == b["equal"] == 19
        assert abs(D(a["signed_mean"])-D(sign)/180) < D("1e-25")
        assert D(component["last_sample_mean_change"]) == D(delta)/2
        assert panel["overnight"] == original["panels"][key]["overnight"]
        assert panel["overnight"]["last_turnover_date"] == DAYS[-2]
    db.execute("UPDATE bars SET turnover_rate=99 WHERE trade_date>?", [DAY])
    db.execute("DELETE FROM valuation WHERE trade_date>?", [DAY])
    assert report() == updated


def test_lagged_overnight_sign_depends_only_on_prior_change(sample):
    db, _ = sample
    db.execute("UPDATE bars SET turnover_rate=2 WHERE symbol=? AND trade_date=?", [A, DAYS[-2]])
    overnight = report()["panels"]["native"]["overnight"]
    assert overnight["turnover_lag"] == 1 and overnight["first_target"] == DAYS[2]
    a, b = overnight["results"]
    assert a["last_change"] == "-0.03" and a["last_sign"] == -1
    assert [a["signed_mean"], b["signed_mean"]] == ["0.005", "-0.005"]


def test_no_splicing_across_dates_stocks_or_bases(sample):
    db, _ = sample
    db.execute("UPDATE bars SET turnover_rate=NULL WHERE trade_date=? AND symbol=?", [DAYS[5], A])
    db.execute("DELETE FROM valuation WHERE trade_date=? AND symbol=?", [DAYS[8], B])
    bad = report()
    assert bad["status"] == "blocked"
    assert bad["inputs"][0]["native_gaps"] == {"missing_turnover_pct": [DAYS[5]]}
    assert bad["inputs"][1]["proxy_gaps"] == {"missing_valuation": [DAYS[8]]}
    for key, s, index in (("native", A, 5), ("turnover_proxy", B, 8)):
        for name, lag in peer.OFFSETS.items():
            p = bad["panels"][key][name]
            assert p["results"] == [] and p["blocker"] == "incomplete_panel"
            assert p["unusable_change_targets"][s] == DAYS[index+lag:index+lag+2]
            assert not any(p["missing_return_dates"].values())


def test_latest_bad_valuation_never_resurrects_prior_or_blocks_unrelated_dates(sample):
    db, _ = sample
    before = report()
    db.execute("""INSERT INTO valuation SELECT * REPLACE ('newer' AS layer, 11 AS close)
                  FROM valuation WHERE trade_date=? AND symbol=?""", [DAY, A])
    updated = report()
    assert updated["status"] == "partial"
    assert updated["inputs"][0]["proxy_gaps"] == {"valuation_close_mismatch": [DAY]}
    assert updated["panels"]["native"] == before["panels"]["native"]
    proxy = updated["panels"]["turnover_proxy"]
    assert proxy["overnight"] == before["panels"]["turnover_proxy"]["overnight"]
    assert proxy["daytime"]["status"] == proxy["close_return"]["status"] == "blocked"


def test_ex_date_blocks_only_cross_day_returns(sample):
    db, _ = sample
    db.execute("""INSERT INTO market.corporate_action (symbol, ex_date, action_type, source_name)
                  VALUES (?, ?, 'split', 's')""", [A, DAYS[5]])
    data = report()
    assert data["status"] == "partial"
    assert data["inputs"][0]["price_gaps"] == {"ambiguous_distribution": [DAYS[5]]}
    for basis in data["panels"].values():
        assert basis["daytime"]["status"] == "ok"
        for key in ("overnight", "close_return"):
            assert basis[key]["missing_return_dates"][A] == [DAYS[5]]


def test_short_history_keeps_twenty_daytime_observations_with_one_turnover_seed(sample):
    db, _ = sample
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[1]])
    data = report()
    assert data["status"] == "partial" and data["calendar_shortfall"] == 1
    for panel in data["panels"].values():
        assert panel["daytime"]["status"] == panel["close_return"]["status"] == "ok"
        assert panel["overnight"]["calendar_shortfall"] == 1
        assert panel["overnight"]["unusable_change_targets"] == {A: [DAYS[2]], B: [DAYS[2]]}
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAY])
    last = report()
    assert last["status"] == "blocked"
    assert last["panels"]["native"]["daytime"]["target_shortfall"] == 19


def test_missing_manifest_and_invalid_turnover_column_never_masquerade_as_missing_days(
    sample, monkeypatch,
):
    db, _ = sample

    def invalid(*args):
        raise ValueError("private")

    monkeypatch.setattr(peer.rates.market, "valuation_layers", invalid)
    report1 = report()
    assert report1["valuation_issue"] == "invalid_valuation_inventory"
    assert report1["status"] == "partial" and report1["inputs"][0]["proxy_gaps"] is None
    db.execute("ALTER TABLE bars ALTER COLUMN turnover_rate TYPE VARCHAR")
    bad = report()
    assert bad["status"] == "blocked" and bad["inputs_sha256"] != report1["inputs_sha256"]
    assert bad["inputs"][0]["native_gaps"] == {"invalid_turnover_pct": DAYS}


def test_cli_and_membership_limits(sample, capsys):
    _, calls = sample
    args = ["--as-of", str(DAY), "--symbol", A, "--release-tag", "delta"]
    for extra in ([], ["--symbol", A], ["--symbol", "510300.SH"]):
        assert peer.main(args+extra) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert not calls
    assert peer.main(args+["--symbol", B]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
