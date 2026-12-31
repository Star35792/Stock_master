"""Regression tests for the opt-in generation and cash-only study."""

from collections import Counter
from datetime import date
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace as Row

import duckdb
import pytest

from scripts.research import (
    lake_execution_bounds as bounds,
    lake_market,
    lake_pure_policy as policy,
    migrate_research_lake as migration,
    mixed_cash_orders as orders,
)
from tests.test_mixed_account_market import A, B, S, session


def test_content_checks_include_duplicates_types_and_revisions():
    with duckdb.connect() as c:
        q = "SELECT 2.5000::DECIMAL(18,4) AS close"
        migration.identical(c, q, q)
        for bad in (
            q + " UNION ALL " + q,
            q.replace("2.5000", "2.5001"),
            q.replace("18,4", "18,3"),
        ):
            with pytest.raises(ValueError):
                migration.identical(c, q, bad)
        with pytest.raises(ValueError, match="null logical key"):
            migration.stats(c, "SELECT NULL AS symbol, NULL AS list_date", "market.security")
        assert not lake_market.install(c, "another-tag")


def test_delta_winner_masks_bad_price_before_quality_filtering():
    with duckdb.connect() as c:
        c.execute("""
            ATTACH ':memory:' AS ctrl;
            CREATE SCHEMA market;
            CREATE SCHEMA ctrl.market;
            CREATE TABLE market.daily_bar AS
            SELECT '600000.SH' AS symbol, DATE '2024-02-21' AS trade_date,
                   'none' AS adjust_type,'suspect' AS quality_status,true AS is_suspect;
            CREATE TABLE ctrl.market.daily_bar AS
            SELECT * REPLACE('trusted' AS quality_status,false AS is_suspect) FROM market.daily_bar;
            INSERT INTO ctrl.market.daily_bar SELECT * REPLACE('600001.SH' AS symbol)
            FROM ctrl.market.daily_bar
        """)
        blocks = migration.project(c, "market.daily_bar", "true")
        assert c.execute(blocks["market.daily_bar"]).fetchall() == []
        assert c.execute(blocks["tail.daily_bar"]).fetchone()[0] == "600001.SH"
        c.execute("INSERT INTO market.daily_bar FROM market.daily_bar")
        with pytest.raises(ValueError, match="duplicate pinned"):
            migration.project(c, "market.daily_bar", "true")


def test_partitions_cover_once_and_only_key_time():
    with duckdb.connect() as c:
        for name in migration.LARGE:
            terms = [f"({p})::INT" for _, p in migration.split(name)]
            sql = (
                "SELECT min(n),max(n) FROM (SELECT "
                + "+".join(terms)
                + """ AS n FROM
                (SELECT unnest(generate_series(DATE '1980-01-01',DATE '2030-01-01',
                    INTERVAL 1 DAY))::DATE AS trade_date))"""
            )
            assert c.execute(sql).fetchone() == (1, 1)
    assert all(
        "report_date" not in cond for _, cond in migration.split("fundamental.financial_statement")
    )


def test_lake_transaction_restart_and_read_only_when_installed(tmp_path):
    with duckdb.connect() as c:
        if not c.execute(
            "SELECT installed FROM duckdb_extensions() WHERE extension_name='ducklake'"
        ).fetchone()[0]:
            pytest.skip("integration requires the local signed DuckLake extension")
        migration.attach(c, tmp_path)
        c.execute("CREATE TABLE lake.marks AS SELECT 1.0000::DECIMAL(18,4) AS px")
        with pytest.raises(ValueError, match="abort"), migration.transaction(c):
            c.execute("INSERT INTO lake.marks VALUES (3.9999)")
            raise ValueError("abort")
        snap = c.execute("FROM lake.current_snapshot()").fetchone()[0]
    with duckdb.connect() as c:
        migration.attach(c, tmp_path, snapshot=snap)
        assert c.execute("FROM lake.marks").fetchall() == [(D("1.0000"),)]
        with pytest.raises(duckdb.Error, match="read-only"):
            c.execute("INSERT INTO lake.marks VALUES (4)")


@pytest.mark.parametrize("stress", [False, True])
def test_full_partial_and_blocked_orders_do_not_spend_unfilled_cash(stress):
    order = orders.Order(A, S, 400, D(11), D(4500), False)
    d = session()
    full = bounds.constrained(d, order, 0, stress, set(), 4)
    one = bounds.constrained(d, order, 0, stress, set(), 1)
    none = bounds.constrained(d, order, 0, stress, set(), 0)
    assert full.remaining == 0 and full.filled == 400
    assert (one.filled, one.remaining, one.reason) == (100, 300, "partial")
    assert (
        one.cash_change
        == orders.quote(stress, S, B, "buy", D(10), 100, tariffs=orders.HUAXIN).cash_change
    )
    assert one.friction > full.friction / 4
    assert not none.cash_change and none.remaining == 400
    sell = orders.Order(A, S, -400, D(9), D(), False)
    part = bounds.constrained(d, sell, 400, stress, set(), 1)
    assert part.remaining == -300 and part.cash_change > 0
    for issue, px, reason in [(order, 11, "limit_up"), (sell, 9, "limit_down")]:
        bad = session()
        bad.inputs.quotes[S, B].open = D(px)
        hit = bounds.constrained(bad, issue, 400, stress, set(), 1)
        assert hit.reason == reason and hit.filled == 0 and not hit.cash_change
    halt = bounds.constrained(d, sell, 400, stress, {S}, 2)
    assert not halt.filled and halt.cash_change == 0 and halt.remaining == -400


def test_stable_priority_neither_drops_nor_backfills_missing_history():
    picks = tuple(Row(symbol=s) for s in "abcde")
    watch = {
        s: Row(annual_cash=v)
        for s, v in zip("abcde", [(1, 2, 3), (1, 2, 2), (2, 2, 1), None, (2, 3, 4)], strict=True)
    }
    menu = Row(
        previous=None,
        close=policy.audit.base.selection.Close({"income": picks}, {}, watch, 5, 4, 4, "proof"),
    )
    assert policy.reorder(menu) == picks
    menu.previous = frozenset("bcde")
    assert "".join(p.symbol for p in policy.reorder(menu)) == "beacd"
    assert menu.close["income"] == picks


def test_hold_review_requires_cross_year_both_conditions_and_no_pending_duplicate():
    day = date(2026, 2, 2)
    policy_obj = policy.Review()
    book = Row(
        days=[day],
        setup=Row(offset=0, interval=60),
        audit=Counter(),
        holdings={S: 100},
        tariffs=orders.HUAXIN,
        cash=D(0),
        prices={S: D(10)},
    )
    market = Row(day=day, industry=lambda s: "bank")
    row = Row(annual_cash=(D(3), D(2), D(1)), conservative=Fraction(1, 20), peer_yield=None)
    close = policy.audit.base.selection.Close({"income": ()}, {}, {S: row}, 0, 0, 0, "proof")
    menu = policy.audit.base.Menu(day, (), close, None)
    policy_obj.bought[S] = 2025

    def decide():
        return policy_obj.decide(book, market, menu, D(1000))

    assert decide() is None
    row.peer_yield = Fraction(1, 20)
    assert decide() is None
    row.peer_yield = Fraction(1, 10)
    policy_obj.bought[S] = 2026
    assert decide() is None
    policy_obj.bought[S] = 2025
    assert decide() == {} and decide() == {}
    assert len(policy_obj.events) == 1


def test_reject_changed_snapshot_and_ledger_after_restart(tmp_path, monkeypatch):
    """Give the staging code a single, synthetic six-row #89–94 control source."""
    from copy import deepcopy

    monkeypatch.setattr(migration.src, "KEYS", {"strategy.backtest_run": "id"})
    monkeypatch.setattr(migration.src, "guards", lambda: None)
    with duckdb.connect() as c:
        if not c.execute(
            "SELECT installed FROM duckdb_extensions() WHERE extension_name='ducklake'"
        ).fetchone()[0]:
            pytest.skip("integration requires the local signed DuckLake extension")
        c.execute("""
            ATTACH ':memory:' AS hist;
            CREATE SCHEMA hist.strategy;
            CREATE TABLE hist.strategy.backtest_run AS
                SELECT i AS id, '{}'::JSON AS parameters, 'success' AS status,
                    'synthetic' AS data_version FROM range(89,95) AS t(i)
        """)
        assert migration.migrate(c, tmp_path, limit=1) is None
        version = c.execute("FROM lake.current_snapshot()").fetchone()[0]
    with duckdb.connect() as c:
        assert migration.migrate(c, tmp_path) == version
        assert c.execute("SELECT count(*) FROM lake.strategy.backtest_run").fetchone() == (6,)
    with duckdb.connect() as c:
        tables = migration.verify(c, tmp_path, version)
        ready = dict(snapshot=version, tables=tables)
        migration.check_generation(c, tmp_path, ready)
        damaged = deepcopy(ready)
        damaged["tables"]["strategy.backtest_run"]["rows"] = 7
        with pytest.raises(ValueError, match="table receipts"):
            migration.check_generation(c, tmp_path, damaged)
    with duckdb.connect() as c:
        migration.attach(c, tmp_path, snapshot=version - 1)
        with pytest.raises(ValueError, match="wrong catalog snapshot"):
            migration.check_generation(c, tmp_path, dict(ready, snapshot=version - 1))


def test_context_reset_on_error_or_bad_release(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(lake_market, "verify_ready", lambda: {"source": "digest", "snapshot": 10})
    monkeypatch.setattr(lake_market.src, "source", lambda: nullcontext(None))
    monkeypatch.setattr(lake_market.src, "inventory", lambda c: {})
    monkeypatch.setattr(lake_market.src, "checkpoint_hash", lambda info: "digest")
    with pytest.raises(ValueError, match="wrong warm release"), lake_market.snapshot():
        lake_market.install(None, "different")
    assert not lake_market.install(None, "different")
    with pytest.raises(ValueError, match="nested"), lake_market.snapshot(), lake_market.snapshot():
        pass
    assert not lake_market.install(None, "different")


def test_paths_serialization_detects_actual_divergence_not_container(tmp_path, monkeypatch):
    import gzip
    import json

    from scripts.research import lake_replay_audit as a

    monkeypatch.setattr(a, "FOLDER", tmp_path)
    control = dict(paths=[[[12, "unmodified"]]], proof={"old": "old"}, result={"panel": "test"})
    a.archive("20261229-1234", "source", control)
    path = next(tmp_path.glob("*.json.gz"))
    baseline = json.loads(gzip.decompress(path.read_bytes()))
    assert a.check(baseline, control) == 12
    control["paths"][0][0][1] = "altered"
    with pytest.raises(ValueError, match="period 0, account 0"):
        a.check(baseline, control)


def test_match_both_costs_and_report_distinct_worst_populations():
    from scripts.research import lake_paired_report as pairs

    rows = []
    for arm in ["candidate", "base"]:
        for stress in [False, True]:
            for offset in range(0, 60, 3):
                row = dict(name=arm, interval=60, supplemental=False, stress=stress, offset=offset)
                if arm == "base" and offset == 0 and stress:
                    row["blocked"] = "unresolved"
                else:
                    row.update(
                        total="0.1",
                        cagr="0.05",
                        sharpe="1",
                        turnover="0.2",
                        friction="10",
                        drawdown="-0.1",
                    )
                    if arm == "candidate":
                        row.update(
                            total="0.12", sharpe="1.3", drawdown="-0.2" if not offset else "-0.08"
                        )
                rows.append(row)
    cases = pairs.period(
        dict(start="start", end="end", accounts=rows + [dict(r, supplemental=True) for r in rows]),
        "candidate",
        "base",
        60,
    )
    case = cases["cases"][0]
    assert case["complete"] == case["control_complete"] == 20
    assert case["worst"] == D("-0.20") and case["paired_worst"] == D("-0.08")
    assert case["paired_control_worst"] == D("-0.10")
    assert case["matched_offsets"] == list(range(3, 60, 3)) == cases["same"]
    assert cases["passed"] and case["paired"] == 19
    with pytest.raises(ValueError, match="incomplete offset"):
        pairs.layer(rows[:-1], "candidate", "base", 60, False, False)


def test_refuse_replaced_or_unbound_trial(monkeypatch, tmp_path):
    from scripts.research import lake_paired_report as pairs

    monkeypatch.setattr(pairs.policy.audit, "FOLDER", tmp_path)
    (tmp_path / f"{pairs.FROZEN}-lake-trial.json.gz").write_bytes(b"replaced")
    with pytest.raises(ValueError, match="trial receipt mismatch"):
        pairs.verify_archive(pairs.FROZEN)
    with pytest.raises(ValueError, match="require source"):
        pairs.verify_archive("20261229-2359")


@pytest.mark.parametrize("change", ["none", "fees", "next_open"])
def test_traced_auctions_reconcile_fee_and_raw_open(change):
    quote = orders.quote(False, S, B, "buy", D("10"), 200, tariffs=orders.HUAXIN)
    result = dict(
        fees={k: str(getattr(quote, k)) for k in policy.audit.study.ledger.FEES},
        trades=1,
        stress=False,
        friction=str(quote.total_cost),
        trace=dict(
            fills=[
                (
                    str(A),
                    str(B),
                    S,
                    200,
                    "11",
                    "10",
                    str(quote.total_cost),
                    str(quote.cash_change),
                    "4000",
                    "inferred_pre_close",
                    False,
                )
            ]
        ),
    )
    trial = dict(result=dict(continuous=dict(accounts=[result]), windows=[]))
    with duckdb.connect() as c:
        c.execute("""
          ATTACH ':memory:' AS lake;
          CREATE SCHEMA lake.market;
          CREATE TABLE lake.market.trading_calendar AS SELECT
            unnest([DATE '2025-04-01',DATE '2025-04-02']) AS trade_date,
            true AS is_open, 'SH' AS exchange;
          CREATE TABLE lake.market.security AS SELECT '600000.SH' AS symbol,
            DATE '2000-01-01' AS list_date,NULL::DATE AS delist_date;
          CREATE TABLE lake.market.security_status_event AS SELECT '600000.SH' AS symbol,
            DATE '2025-04-02' AS trade_date,'normal' AS status;
          CREATE TABLE lake.market.daily_bar AS SELECT '600000.SH' AS symbol,
            DATE '2025-04-02' AS trade_date,10.00 AS open,false AS is_suspect,
            false AS is_suspended, 'trusted' AS quality_status, 'stock' AS security_type,
            500 AS volume,5000 AS amount
        """)
        if change == "fees":
            result["fees"]["commission"] = "0"
            with pytest.raises(ValueError, match="fee breakdown"):
                bounds.verify_traces(trial, c)
        elif change == "next_open":
            c.execute("UPDATE lake.market.daily_bar SET open=9.00")
            with pytest.raises(ValueError, match="auction trace conflicts"):
                bounds.verify_traces(trial, c)
        else:
            audit = bounds.verify_traces(trial, c)
            assert audit["fills"] == audit["multi_lot"] == audit["keys"] == 1
            assert not audit["tradability_verified"]
