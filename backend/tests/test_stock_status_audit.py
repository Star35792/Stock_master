import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import ExDateEvent
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research import (
    compare_stock_candidate_risk,
    compare_stock_factor_portfolios,
    compare_stock_replacements,
    compare_stock_scope_exposure,
    replay_dynamic_stock_pool,
)
from scripts.research.stock_status_audit import BAND_RULE_VERSION, StatusAudit, _digest

SYMBOL = "600519.SH"
DAYS = [date(2023, 1, 9) + timedelta(days=i) for i in range(5)]


@pytest.mark.parametrize("entry", [
    compare_stock_candidate_risk, compare_stock_factor_portfolios,
    compare_stock_replacements, compare_stock_scope_exposure,
])
def test_research_reports_record_the_band_version_even_without_audit_details(entry, monkeypatch):
    monkeypatch.setattr(replay_dynamic_stock_pool, "WarmLayerStore", object)
    monkeypatch.setattr(replay_dynamic_stock_pool, "verified_files", lambda *args: {})
    assert entry.run(periods=[])["band_rule_version"] == BAND_RULE_VERSION


@pytest.fixture
def con():
    with duckdb.connect(":memory:") as db:
        db.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security_status_event (
                symbol VARCHAR,trade_date DATE,status VARCHAR,source_name VARCHAR,batch_id BIGINT
            );
            CREATE SCHEMA market;
        """)
        db.execute("""
            CREATE TABLE market.daily_bar AS SELECT ? symbol, unnest(?) AS trade_date,
                'stock' security_type, 'none' adjust_type, 10.00 AS open, 10.00 AS close,
                10.00 AS low, 10.00 AS high, 10.00 AS pre_close, 1000 volume, 10000 amount,
                NULL turnover_rate, NULL::DECIMAL(10,2) limit_up, NULL::DECIMAL(10,2) limit_down,
                false is_suspended, NULL::VARCHAR special_treatment_status, 'example' source_name,
                1 source_count, 100 quality_score, 'trusted' quality_status, false is_suspect,
                1 selected_raw_id
        """, [SYMBOL, DAYS])
        yield db


def events(con, states):
    con.executemany(
        "INSERT INTO control.market.security_status_event VALUES (?,?,?,'baostock',1)",
        [(SYMBOL, DAYS[i], s) for i, s in states],
    )


def quotes(con):
    return WarmResearchReadRepository(con).list_daily_bars(
        start_date=DAYS[0], end_date=DAYS[-1], adjust_type="none", symbols=[SYMBOL],
    )


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize(("status", "old_lower"), [("normal", "9.00"), ("st", "9.50")])
def test_chinext_checks_open_and_slippage_using_execution_day(con, missing, status, old_lower):
    symbol = "300001.SZ"
    days = [date(2020, 8, d) for d in (19, 20, 21, 24, 25)]
    for old, day in zip(DAYS, days, strict=True):
        con.execute("UPDATE market.daily_bar SET trade_date=?, symbol=? WHERE trade_date=?",
                    [day, symbol, old])
        con.execute("INSERT INTO control.market.security_status_event VALUES (?,?,?,'source',1)",
                    [symbol, day, status])
    if missing:
        con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    con.execute("UPDATE market.daily_bar SET limit_up=10.80, limit_down=9.20 WHERE trade_date=?",
                [days[-1]])
    bars = {(b.symbol, b.trade_date): b for b in WarmResearchReadRepository(con).list_daily_bars(
        start_date=days[0], end_date=days[-1], adjust_type="none", symbols=[symbol],
        enrich_price_limits=False,
    )}
    stored = StatusAudit(con, {symbol: days}, {}, Decimal(2), stored_quotes=bars)
    audit = stored.with_adjacent_closes(bars, {}, days)
    assert BAND_RULE_VERSION == audit.evidence["band_rule_version"] == "a_share_price_band_v2"
    assert audit.bands[symbol, days[-1]] == ("stored_unverified", Decimal("10.80"), Decimal("9.20"))
    before, after = (bars[symbol, d] for d in days[2:4])
    before.open = after.open = Decimal(old_lower)
    assert not audit.check(before).can_sell and audit.check(after).can_sell
    before.open = after.open = Decimal(old_lower) + Decimal("0.001")
    assert not audit.check(before).can_sell
    before.open = after.open = Decimal("11")
    assert not audit.check(before).can_buy
    assert audit.check(after).can_buy == (status == "normal")
    if missing:
        assert stored.bands[symbol, days[2]][0] == "missing_reference"
        assert (symbol, days[2]) in audit.adjacent_keys


def test_infer_only_from_adjacent_trusted_close_and_leave_stored_inputs_untouched(con):
    events(con, [(i, "normal") for i in range(5)])
    con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    con.execute("UPDATE market.daily_bar SET limit_up=11 WHERE trade_date=?", [DAYS[4]])
    action = ExDateEvent(Decimal("0.5"), Decimal(), "cash_dividend")
    actions = {DAYS[1]: {SYMBOL: action}}
    bars = {(b.symbol, b.trade_date): b for b in quotes(con)}
    stored = StatusAudit(con, {SYMBOL: DAYS}, actions, Decimal(2), stored_quotes=bars)
    bars[SYMBOL, DAYS[1]].is_suspect = True
    bars[SYMBOL, DAYS[2]].is_suspended = True
    inferred = stored.with_adjacent_closes(bars, actions, DAYS)
    assert inferred.evidence["adjacent_references"] == 1
    assert inferred.bands[SYMBOL, DAYS[1]] == (
        "inferred_ex_date", Decimal("10.45"), Decimal("8.55")
    )
    assert inferred.bands[SYMBOL, DAYS[4]][0] == "invalid_stored"
    assert all(inferred.bands[SYMBOL, DAYS[i]][0] == "missing_reference" for i in [0, 2, 3])
    assert stored.bands[SYMBOL, DAYS[1]][0] == "missing_reference"
    assert all(b.pre_close is None for b in bars.values())
    assert "adjacent_references" not in stored.evidence
    with pytest.raises(ValueError, match="ordered unique"):
        stored.with_adjacent_closes(bars, actions, DAYS[::-1])


def test_adjacent_reference_never_skips_suspended_or_missing_day(con):
    events(con, [(i, "normal") for i in [0, 2, 3, 4]])
    con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    bars = {(b.symbol, b.trade_date): b for b in quotes(con) if b.trade_date != DAYS[3]}
    audit = StatusAudit(con, {SYMBOL: [DAYS[0], *DAYS[2:]]}, {}, Decimal(2), stored_quotes=bars)
    actual = audit.with_adjacent_closes(bars, {}, DAYS)
    assert actual.evidence["adjacent_references"] == 0
    assert actual.bands[SYMBOL, DAYS[2]][0] == "missing_reference"
    assert actual.bands[SYMBOL, DAYS[4]][0] == "missing_reference"


@pytest.mark.parametrize("count", [0, 1, 1024, 1025, 2050])
def test_bounded_digest_preserves_original_evidence_encoding(count):
    rows = [(SYMBOL, DAYS[i % len(DAYS)], "正常", Decimal("10.00"), i) for i in range(count)]
    original = json.dumps(rows, default=str, sort_keys=True).encode()
    assert _digest(iter(rows)) == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize("batch_size", [1, 2, 4, 1024])
def test_source_evidence_and_same_day_conflicts_survive_fetch_boundaries(
    con, monkeypatch, batch_size,
):
    monkeypatch.setattr("scripts.research.stock_status_audit._CHUNK_SIZE", batch_size)
    rows = [
        (SYMBOL, DAYS[0], "normal", "a", 1),
        (SYMBOL, DAYS[1], "normal", "a", 1),
        (SYMBOL, DAYS[1], "st", "b", 2),
        (SYMBOL, DAYS[2], "normal", "a", 1),
        (SYMBOL, DAYS[2], "normal", "b", None),
        (SYMBOL, DAYS[3], "suspended", "a", 1),
        (SYMBOL, DAYS[4], "normal", "a", 1),
        (SYMBOL, DAYS[4], "normal", "b", 2),
    ]
    con.executemany(
        "INSERT INTO control.market.security_status_event VALUES (?,?,?,?,?)", rows[::-1]
    )
    # One day is outside the symbol's calendar but still part of the source digest.
    calendar = {SYMBOL: [*DAYS[:3], DAYS[4]]}
    audit = StatusAudit(con, calendar, {}, Decimal(2))
    assert audit.status == {
        (SYMBOL, DAYS[i]): state
        for i, state in [(0, "normal"), (1, "conflict"), (2, "unknown"), (4, "normal")]
    }
    assert audit.evidence["source_rows"] == {"a": 5, "b": 3}
    assert audit.evidence["source_batches"] == 2
    expected = hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()
    assert audit.evidence["observations_sha256"] == expected


def test_missing_conflicting_and_nontradable_statuses_never_fill(con):
    events(con, [(0, "normal"), (2, "st"), (2, "normal"), (3, "suspended"), (4, "delisted")])
    audit = StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2))
    bars = quotes(con)
    assert audit.check(bars[0]).can_buy
    assert [audit.check(b).reason for b in bars[1:]] == [
        "status:unknown", "status:conflict", "status:suspended", "status:delisted",
    ]
    assert all(not audit.check(b).can_buy and not audit.check(b).can_sell for b in bars[1:])
    assert audit.evidence["security_days"] == 5
    assert audit.evidence["states"]["unknown"] == 1
    prior = audit.evidence["observations_sha256"]
    events(con, [(1, "normal")])
    assert StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2)).evidence["observations_sha256"] != prior


def test_bands_are_paired_and_st_ex_date_references_are_rebuilt(con):
    events(con, list(enumerate(["st", "star_st", "normal", "normal", "normal"])))
    con.execute("UPDATE market.daily_bar SET pre_close=NULL WHERE trade_date=?", [DAYS[2]])
    con.execute("UPDATE market.daily_bar SET limit_up=11 WHERE trade_date>=?", [DAYS[3]])
    con.execute("UPDATE market.daily_bar SET limit_down=9,open=11 WHERE trade_date=?", [DAYS[4]])
    action = ExDateEvent(Decimal(1), Decimal(0), "cash_dividend")
    audit = StatusAudit(con, {SYMBOL: DAYS}, {DAYS[1]: {SYMBOL: action}}, Decimal(2))
    bars = quotes(con)
    assert not audit.check(bars[0]).can_buy and audit.check(bars[0]).can_sell
    assert audit.bands[SYMBOL, DAYS[0]] == ("inferred_pre_close", Decimal("10.50"), Decimal("9.50"))
    assert audit.bands[SYMBOL, DAYS[1]] == ("inferred_ex_date", Decimal("9.45"), Decimal("8.55"))
    assert audit.check(bars[1]).reason == "limits:inconsistent_open"
    assert audit.check(bars[2]).reason == "limits:missing_reference"
    assert audit.check(bars[3]).reason == "limits:invalid_stored"
    assert not audit.check(bars[4]).can_buy and audit.check(bars[4]).can_sell
    bars[4].open = Decimal("10.999")
    assert not audit.check(bars[4]).can_buy
    bars[4].open = Decimal("9.001")
    assert not audit.check(bars[4]).can_sell
    assert audit.evidence["bands"]["stored_unverified"] == 1


def test_real_engine_preserves_baseline_and_retries_a_blocked_sell(con):
    events(con, list(enumerate(["normal", "normal", "suspended", "st", "st"])))
    calendar = {SYMBOL: DAYS}
    audit = StatusAudit(con, calendar, {}, Decimal(2))
    bars = quotes(con)
    signals = [TargetWeightSignal(DAYS[i], SYMBOL, Decimal(weight))
               for i, weight in [(0, 1), (1, 0), (3, 1)]]
    inputs = dict(bars=bars, signals=signals, execution_calendar=calendar)
    capital = Decimal(100000)
    base = DailyEventBacktestEngine(initial_cash=capital).run(**inputs)
    constrained = DailyEventBacktestEngine(
        initial_cash=capital, tradability_policy=audit
    ).run(**inputs)
    assert [t.trade_date for t in base.trades] == [DAYS[1], DAYS[2], DAYS[4]]
    assert [t.trade_date for t in constrained.trades] == [DAYS[1], DAYS[3]]
    assert constrained.trades[-1].side == "sell"
    info = audit.report(bars, base, constrained)
    assert info["blocked_attempts"] == {"status:suspended": 1, "status:st_buy": 1}
    assert info["baseline_restricted_fills"] == info["blocked_attempts"]
    assert info["fill_bands"] == {"inferred_pre_close": 2}
    assert DailyEventBacktestEngine(initial_cash=capital).run(**inputs) == base
    with pytest.raises(ValueError, match="violated constraints"):
        audit.report(bars, base, SimpleNamespace(trades=base.trades))


def test_unknown_status_groups_retries_and_counts_missing_lineage_separately(con):
    events(con, [(0, "normal"), (1, "normal"), (4, "normal")])
    con.execute(
        "INSERT INTO control.market.security_status_event VALUES (?,?,'normal','test',NULL)",
        [SYMBOL, DAYS[3]],
    )
    calendar = {SYMBOL: DAYS}
    audit = StatusAudit(con, calendar, {}, Decimal(2))
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(100000), tradability_policy=audit,
    ).run(
        bars=quotes(con), execution_calendar=calendar,
        signals=[TargetWeightSignal(DAYS[i], SYMBOL, Decimal(w)) for i, w in [(0, 1), (1, 0)]],
    )
    report = audit.unknown_targets(result)
    assert report["causes"] == {"no_observation": 1, "incomplete_lineage": 1}
    assert report["attempts"] == 2 and report["targets"] == report["symbols"] == 1
    assert report["outcomes"] == {"filled": 1} and report["sides"] == {"sell": 1}
    target = report["details"][0]
    assert target["signal_date"] == DAYS[1] and target["ended_on"] == DAYS[4]
    assert target["terminal_reason"] is None
    assert [a["trade_date"] for a in target["attempts"]] == DAYS[2:4]
    assert [t.trade_date for t in result.trades] == [DAYS[1], DAYS[4]]


def test_unknown_status_keeps_same_symbol_targets_separate_and_follows_replacements(con):
    events(con, [(0, "normal")])
    audit = StatusAudit(con, {SYMBOL: DAYS[:4]}, {}, Decimal(2))

    def attempt(signal, day, status="blocked_final", reason="status:unknown"):
        return SimpleNamespace(
            symbol=SYMBOL, signal_date=DAYS[signal], trade_date=DAYS[day],
            status=status, reason=reason, side="sell",
        )

    events_seen = [
        attempt(0, 1, "retry_scheduled"),
        attempt(0, 2, "superseded", "new target"),
        attempt(2, 3, "retry_scheduled"),
        attempt(2, 4, "blocked_final", "limits:lower"),
        attempt(3, 4),
    ]
    result = SimpleNamespace(execution_events=events_seen, trades=[])
    report = audit.unknown_targets(result)
    assert report["targets"] == 3 and report["symbols"] == 1
    assert report["outcomes"] == {"superseded": 1, "blocked_final": 2}
    assert report["causes"] == {"no_observation": 2, "outside_calendar": 1}
    assert report["details"][1]["ended_on"] == DAYS[4]
    assert report["details"][1]["terminal_reason"] == "limits:lower"
    assert report["details"][2]["terminal_reason"] == "status:unknown"
    with pytest.raises(ValueError, match="terminal event"):
        audit.unknown_targets(SimpleNamespace(execution_events=events_seen, trades=[attempt(0, 4)]))
    with pytest.raises(ValueError, match="disagrees"):
        audit.unknown_targets(SimpleNamespace(execution_events=[attempt(0, 0)], trades=[]))
