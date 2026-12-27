from datetime import timedelta

import duckdb
import pytest

from scripts.research import verify_stock_factor_freeze as frozen


def test_no_advancing_past_market_or_status_gaps_and_no_61st_session():
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE market.trading_calendar AS
              SELECT exchange, DATE '2026-12-28'+i::INT trade_date, true is_open
              FROM range(61) t(i) CROSS JOIN (VALUES ('BJ'),('SZ'),('SH')) x(exchange);
            CREATE TABLE market.daily_bar AS
              SELECT trade_date, 'stock' security_type,'trusted' quality_status,
                  'none' adjust_type,false is_suspect,false is_suspended,
                  1 AS open,1 AS close,1 AS amount,1 AS volume
              FROM market.trading_calendar WHERE exchange='SH';
            CREATE TABLE control.market.security_status_event AS
              SELECT trade_date,'test' source_name,1 batch_id FROM market.daily_bar;
        """)
        ready = frozen.coverage(con)
        assert ready["state"] == "dates_present" and ready["scheduled"] == 60
        assert ready["signal_dates"] == [frozen.FIRST + timedelta(days=i) for i in (0, 20, 40)]
        assert ready["last_scheduled"] == frozen.FIRST + timedelta(days=59)
        con.execute(
            "UPDATE market.daily_bar SET is_suspect=true WHERE trade_date=?", [frozen.FIRST]
        )
        con.execute(
            "UPDATE control.market.security_status_event SET batch_id=NULL WHERE trade_date=?",
            [frozen.FIRST],
        )
        waiting = frozen.coverage(con)
        assert waiting["state"] == "waiting"
        assert waiting["missing_market_dates"] == waiting["missing_status_dates"] == [frozen.FIRST]
        assert waiting["signal_dates"] == ready["signal_dates"]
        con.execute(
            "DELETE FROM market.trading_calendar WHERE exchange='SZ' AND trade_date='2026-12-30'"
        )
        assert frozen.coverage(con)["state"] == "calendar_mismatch"
        con.execute("DELETE FROM market.trading_calendar WHERE trade_date=?", [frozen.FIRST])
        with pytest.raises(ValueError, match="anchor"):
            frozen.coverage(con)


def test_original_gate_cannot_be_replaced_by_new_evidence_or_missing_dates(monkeypatch):
    train = [frozen.CUTOFF - timedelta(days=1), frozen.CUTOFF]
    info = dict(gate="exit", weights={}, fit_sha256="verified")
    monkeypatch.setitem(
        frozen.FROZEN, "sample", ("portfolio", 2, frozen.replay.digest(train), "verified")
    )
    frozen.check_fit("sample", train, info)
    for changes in (dict(gate="pass"), dict(weights={"beta": 1}), dict(fit_sha256="changed")):
        with pytest.raises(ValueError, match="drift"):
            frozen.check_fit("sample", train, {**info, **changes})
    with pytest.raises(ValueError, match="drift"):
        frozen.check_fit("sample", [frozen.FIRST, train[-1]], info)


def test_recheck_verifies_locked_release_first_and_never_infers_a_profit(monkeypatch):
    reads = []

    def verify(store, tag):
        reads.append(tag)
        return dict(tag=tag)

    monkeypatch.setattr(frozen, "verify", verify)
    result = frozen.run("later")
    assert reads == [frozen.RELEASE, "later"]
    assert result["outcome"] == "both_gates_closed" and result["comparable_returns"] is False
    assert result["frozen"]["tag"] == frozen.RELEASE
    assert result["checked_release"]["tag"] == "later"
