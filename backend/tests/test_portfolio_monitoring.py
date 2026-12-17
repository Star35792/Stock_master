from datetime import date, timedelta
from decimal import Decimal as D

import duckdb
import pytest

from app.services import portfolio_monitoring as m

DAY = date(2026, 11, 10)
TICKER = "600000.SH"


def test_stored_weights_and_snapshot_evidence():
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA portfolio;
            CREATE SCHEMA trade;
            CREATE TABLE portfolio.portfolio_plan AS SELECT
                1 id, DATE '2026-11-10' as_of_date, 1500.0 total_equity, 500.0 cash_after;
            CREATE TABLE portfolio.portfolio_target AS SELECT
                1 plan_id,'600000.SH' symbol,100 target_quantity,10.0 price,
                0.6666666667 final_weight;
            CREATE TABLE trade.paper_account_equity_snapshot AS SELECT
                2 id,DATE '2026-11-10' valuation_date,1000.0 total_equity,
                0::DECIMAL(24,4) cash_balance;
            CREATE TABLE trade.paper_account_equity_component AS SELECT
                2 snapshot_id,'600000.SH' symbol,100 quantity,10.0 price,1000.0 market_value,
                DATE '2026-11-10' bar_trade_date,'none' adjust_type,'manual_fixed' quality_status,
                false is_suspect;
        """)
        assert m.load_allocation(db, "plan", 1).weights == {TICKER: D(2) / 3}
        assert m.load_allocation(db, "paper_snapshot", 2).weights == {TICKER: D(1)}
        db.execute("UPDATE trade.paper_account_equity_component SET is_suspect=true")
        with pytest.raises(ValueError, match="valuation"):
            m.load_allocation(db, "paper_snapshot", 2)
        db.execute("UPDATE portfolio.portfolio_target SET final_weight=0.5")
        with pytest.raises(ValueError, match="weight mismatch"):
            m.load_allocation(db, "plan", 1)
        with pytest.raises(ValueError, match="No plan"):
            m.load_allocation(db, "plan", 2)
        db.execute("DELETE FROM trade.paper_account_equity_component")
        db.execute("UPDATE trade.paper_account_equity_snapshot SET cash_balance=1000")
        empty = m.load_allocation(db, "paper_snapshot", 2)
        assert m.exposure(empty, [], [])["max_weight"] == 0
        assert m._risk_history(db, empty, [])["status"] == "empty_portfolio"


def test_incomplete_caps_and_warning_only_limit():
    allocation = m.Allocation("synthetic", None, DAY, {TICKER: D(".75")}, D(".25"))
    members = [(TICKER, None, None, "banks", "stock")]
    detail = m.exposure(allocation, members, [(TICKER, "banks", None), ("B", "food", D(30))])
    assert detail["industry"]["banks"]["float_cap_proxy"] is None
    assert detail["industry"]["food"]["difference"] is None
    assert detail["hhi"] == D(".5625")
    assert m.exposure_warnings(detail, None) == {"status": "not_configured"}
    assert m.exposure_warnings(detail, D(".5"))["excess"] == {"banks": D(".25")}
    assert m.exposure_warnings(detail, D(".75"))["excess"] == {}
    with pytest.raises(ValueError, match="sum to one"):
        m.Allocation("synthetic", None, DAY, {TICKER: D(".75")}, D(".24"))
    bad = [(TICKER, None, DAY, "banks", "stock")]
    assert m.exposure(allocation, bad, [])["invalid_or_delisted"] == [TICKER]


def test_fractional_tail_cash_scaling_and_zero_variance():
    returns = [-D(i) / 100 for i in range(60)]
    table = m.tail_metrics(returns)
    assert table["99"]["historical"]["var"] == table["99"]["historical"]["es"] == D(".59")
    assert table["95"]["historical"]["var"] == D(".56")
    assert table["95"]["historical"]["es"] == D(".58")
    assert table["95"]["normal"]["es"] > table["95"]["normal"]["var"]
    report = m.portfolio_statistics({"A": D(".5"), "B": D(".2")}, {"A": returns, "B": [D(0)] * 60})
    assert report["daily_loss"]["99"]["historical"]["es"] == D(".295")
    assert report["correlations"]["mean"] is None
    assert report["correlations"]["reason"] == "zero_variance"
    with pytest.raises(ValueError, match="aligned"):
        m.portfolio_statistics({"A": D(".5")}, {"A": returns[:-1]})


def test_incomplete_or_mutated_qfq_never_issues_a_risk_estimate(monkeypatch):
    alloc = m.Allocation("synthetic", None, DAY, {TICKER: D(1)}, D(0))
    days = [DAY - timedelta(days=i) for i in reversed(range(61))]
    active = ("r", "hash", days[0], DAY, "trusted")
    monkeypatch.setattr(m.repo, "active_qfq", lambda db: active)
    monkeypatch.setattr(m.repo, "open_days", lambda *args: days)
    monkeypatch.setattr(m.repo, "price_rows", lambda *args: [(TICKER, d, D(10)) for d in days[1:]])
    hashes = iter(["hash", "hash", "hash", "changed"])
    monkeypatch.setattr(m.ReleaseService, "compute_parquet_checksum", lambda _: next(hashes))
    risk = m._risk_history(None, alloc, [])
    assert risk["missing_prices"] == {TICKER: [days[0]]}
    assert "daily_loss" not in risk
    with pytest.raises(ValueError, match="changed"):
        m._risk_history(None, alloc, [])
