"""Contract tests for the tiered provisional-status research scenario (review A2).

The strict ``exact_day_no_st_buys_unknown_blocked_v1`` policy and the
adjacent-close band labels stay frozen; these tests pin the *new* tiered
scenario and its provenance evidence only.
"""

from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.stock_status_audit import (
    ADJACENT_SCENARIO_VERSION,
    BAND_RULE_VERSION,
    TIERED_STATUS_POLICY,
    StatusAudit,
)

SYMBOL = "600519.SH"
DAYS = [date(2023, 1, 9) + timedelta(days=i) for i in range(5)]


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


def observe(con, states):
    if not states:
        return
    con.executemany(
        "INSERT INTO control.market.security_status_event VALUES (?,?,?,'baostock',1)",
        [(SYMBOL, DAYS[i], s) for i, s in states],
    )


def build(con, states, *, drop_reference=True):
    observe(con, states)
    if drop_reference:
        con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    bars = {
        (b.symbol, b.trade_date): b
        for b in WarmResearchReadRepository(con).list_daily_bars(
            start_date=DAYS[0], end_date=DAYS[-1], adjust_type="none", symbols=[SYMBOL],
            enrich_price_limits=False,
        )
    }
    stored = StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2), stored_quotes=bars)
    return stored, bars


def tiered(stored, bars):
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    return adjacent.with_tiered_status(bars, {}, DAYS)


def test_unknown_with_recent_normal_observation_becomes_provisional_and_tradable(con):
    stored, bars = build(con, [(0, "normal")])
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    scenario = adjacent.with_tiered_status(bars, {}, DAYS)
    assert scenario.evidence["scenario_policy"] == TIERED_STATUS_POLICY
    assert scenario.evidence["band_rule_version"] == BAND_RULE_VERSION
    assert scenario.evidence["provisional"] == 4
    assert scenario.evidence["states"]["provisional_normal"] == 4
    for i in range(1, 5):
        source, upper, lower = scenario.bands[SYMBOL, DAYS[i]]
        assert source == "provisional_inferred_pre_close"
        # Same a_share_price_band_v1 rule as an observed normal day: main board +/-10%.
        assert (upper, lower) == (Decimal("11.00"), Decimal("9.00"))
        assert scenario.check(bars[SYMBOL, DAYS[i]]).can_buy
    # The strict policy and the adjacent scenario never provision.
    assert all(stored.status[SYMBOL, DAYS[i]] == "unknown" for i in range(1, 5))
    assert all(adjacent.status[SYMBOL, DAYS[i]] == "unknown" for i in range(1, 5))
    assert stored.check(bars[SYMBOL, DAYS[1]]).reason == "status:unknown"
    assert scenario.evidence["provisional_sha256"] != adjacent.evidence["inputs_sha256"]


def test_provisional_st_allows_sells_but_never_buys(con):
    stored, bars = build(con, [(0, "st")])
    scenario = tiered(stored, bars)
    assert scenario.evidence["states"]["provisional_st"] == 4
    check = scenario.check(bars[SYMBOL, DAYS[1]])
    assert not check.can_buy and check.can_sell
    assert check.reason == "status:st_buy"
    # ST band is +/-5% on the main board.
    assert scenario.bands[SYMBOL, DAYS[1]][1:] == (Decimal("10.50"), Decimal("9.50"))


def test_prior_suspended_conflict_or_missing_observation_stays_blocked(con):
    stored, bars = build(con, [(0, "suspended")])
    assert tiered(stored, bars).status[SYMBOL, DAYS[1]] == "unknown"
    con.execute("DELETE FROM control.market.security_status_event")
    observe(con, [(0, "normal"), (0, "st")])
    stored, bars = build(con, [])
    assert tiered(stored, bars).status[SYMBOL, DAYS[1]] == "unknown"
    con.execute("DELETE FROM control.market.security_status_event")
    stored, bars = build(con, [])
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    scenario = adjacent.with_tiered_status(bars, {}, DAYS)
    assert scenario is adjacent
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"


def test_lookback_bounds_the_carry_forward(con):
    stored, bars = build(con, [(0, "normal")])
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    bounded = adjacent.with_tiered_status(bars, {}, DAYS, max_lookback_sessions=1)
    assert bounded.evidence["provisional"] == 1
    assert bounded.status[SYMBOL, DAYS[1]] == "provisional_normal"
    assert bounded.status[SYMBOL, DAYS[2]] == "unknown"
    with pytest.raises(ValueError, match="max_lookback_sessions"):
        adjacent.with_tiered_status(bars, {}, DAYS, max_lookback_sessions=0)


def test_suspended_or_contradicting_same_day_bar_never_provisions(con):
    stored, bars = build(con, [(0, "normal")])
    bars[SYMBOL, DAYS[1]].is_suspended = True
    scenario = tiered(stored, bars)
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"
    assert scenario.check(bars[SYMBOL, DAYS[1]]).reason in {
        "status:unknown", "status:suspended_or_frozen_mark",
    }
    con.execute("DELETE FROM control.market.security_status_event")
    stored, bars = build(con, [(0, "normal")])
    bars[SYMBOL, DAYS[1]].special_treatment_status = "ST"
    scenario = tiered(stored, bars)
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"
    # Days after the contradicting mark cannot chain through it either.
    assert scenario.status[SYMBOL, DAYS[2]] == "unknown"


def test_untrusted_or_suspect_bar_stays_blocked(con):
    stored, bars = build(con, [(0, "normal")])
    bars[SYMBOL, DAYS[1]].quality_status = "suspect"
    bars[SYMBOL, DAYS[2]].is_suspect = True
    scenario = tiered(stored, bars)
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"
    assert scenario.status[SYMBOL, DAYS[2]] == "unknown"


def test_session_between_observation_and_execution_must_be_clear(con):
    # Own pre_close is available, so every unknown day would otherwise chain
    # straight from the day-0 observation.
    stored, bars = build(con, [(0, "normal")], drop_reference=False)
    assert tiered(stored, bars).evidence["provisional"] == 4
    # A contradicting ST mark on day 2 blocks day 2 itself and day 3 after it.
    bars[SYMBOL, DAYS[2]].special_treatment_status = "ST"
    scenario = tiered(stored, bars)
    assert scenario.status[SYMBOL, DAYS[1]] == "provisional_normal"
    assert scenario.status[SYMBOL, DAYS[2]] == "unknown"
    assert scenario.status[SYMBOL, DAYS[3]] == "unknown"
    assert scenario.status[SYMBOL, DAYS[4]] == "unknown"
    # An untrusted bar in between blocks the same way.
    stored, bars = build(con, [(0, "normal")], drop_reference=False)
    bars[SYMBOL, DAYS[2]].quality_status = "suspect"
    scenario = tiered(stored, bars)
    assert [scenario.status[SYMBOL, d] for d in DAYS[1:]] == [
        "provisional_normal", "unknown", "unknown", "unknown",
    ]
    # A missing bar (e.g. a suspended session dropped from the quotes) also
    # means the status may have changed in between.
    stored, bars = build(con, [(0, "normal")], drop_reference=False)
    del bars[SYMBOL, DAYS[2]]
    scenario = tiered(stored, bars)
    assert scenario.status[SYMBOL, DAYS[3]] == "unknown"
    assert scenario.status[SYMBOL, DAYS[4]] == "unknown"


def test_gap_scan_interacts_with_lookback_limit_and_carried_st(con):
    stored, bars = build(con, [(0, "normal")], drop_reference=False)
    bars[SYMBOL, DAYS[1]].special_treatment_status = "ST"
    # Day 2 is within two sessions of the observation, but day 1 in between
    # contradicts the carried normal state, so it cannot be provisioned.
    bounded = stored.with_adjacent_closes(bars, {}, DAYS).with_tiered_status(
        bars, {}, DAYS, max_lookback_sessions=2,
    )
    assert bounded.status[SYMBOL, DAYS[2]] == "unknown"
    # Carried ST: an intermediate bar explicitly marked normal contradicts it.
    stored, bars = build(con, [(0, "st")], drop_reference=False)
    bars[SYMBOL, DAYS[1]].special_treatment_status = "normal"
    scenario = tiered(stored, bars)
    assert [scenario.status[SYMBOL, d] for d in DAYS[1:]] == ["unknown"] * 4


def test_observation_on_a_non_session_still_provisions_and_scans_next_session(con):
    saturday = DAYS[0] - timedelta(days=2)
    sessions = [saturday - timedelta(days=1), *DAYS]  # Friday, then Mon-Fri
    con.execute(
        "INSERT INTO control.market.security_status_event VALUES (?,?,?,'baostock',1)",
        [SYMBOL, saturday, "normal"],
    )
    bars = {
        (b.symbol, b.trade_date): b
        for b in WarmResearchReadRepository(con).list_daily_bars(
            start_date=DAYS[0], end_date=DAYS[-1], adjust_type="none", symbols=[SYMBOL],
            enrich_price_limits=False,
        )
    }
    # The observation precedes the bar range, so the audit calendar must reach it.
    stored = StatusAudit(con, {SYMBOL: sessions}, {}, Decimal(2), stored_quotes=bars)
    scenario = stored.with_adjacent_closes(bars, {}, sessions).with_tiered_status(
        bars, {}, sessions,
    )
    assert scenario.evidence["provisional"] == 5
    assert scenario.status[SYMBOL, DAYS[0]] == "provisional_normal"
    assert scenario.status[SYMBOL, sessions[0]] == "unknown"  # before the observation
    bars[SYMBOL, DAYS[0]].special_treatment_status = "ST"
    scenario = stored.with_adjacent_closes(bars, {}, sessions).with_tiered_status(
        bars, {}, sessions,
    )
    # DAYS[0] is the first session after the observation: it is scanned.
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"


def test_enriched_limits_never_override_the_carried_state_rule(con):
    # The compare replay enriches every bar with limit_up/limit_down derived
    # from the bar's own (empty) treatment mark before tiering. A carried ST
    # state must still get the ST band, labelled as inferred, not "stored".
    stored, bars = build(con, [(0, "st")], drop_reference=False)
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    for bar in bars.values():
        WarmResearchReadRepository.enrich_bar_price_limits(bar)
    assert bars[SYMBOL, DAYS[1]].limit_up == Decimal("11.00")
    scenario = adjacent.with_tiered_status(bars, {}, DAYS)
    assert scenario.bands[SYMBOL, DAYS[1]] == (
        "provisional_inferred_pre_close", Decimal("10.50"), Decimal("9.50"),
    )
    assert scenario.evidence["provisional"] == 4
    # A band that was really stored before enrichment stays a stored band.
    _, bars = build(con, [(0, "st")], drop_reference=False)
    bars[SYMBOL, DAYS[1]].limit_up = Decimal("10.60")
    bars[SYMBOL, DAYS[1]].limit_down = Decimal("9.40")
    stored = StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2), stored_quotes=bars)
    scenario = stored.with_adjacent_closes(bars, {}, DAYS).with_tiered_status(bars, {}, DAYS)
    assert scenario.bands[SYMBOL, DAYS[1]] == (
        "provisional_stored_unverified", Decimal("10.60"), Decimal("9.40"),
    )


def test_tiered_requires_adjacent_scenario_and_ordered_sessions(con):
    stored, bars = build(con, [(0, "normal")])
    with pytest.raises(ValueError, match="adjacent-close scenario"):
        stored.with_tiered_status(bars, {}, DAYS)
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    with pytest.raises(ValueError, match="ordered unique"):
        adjacent.with_tiered_status(bars, {}, DAYS[::-1])


def test_no_unknown_keys_returns_the_adjacent_scenario_unchanged(con):
    stored, bars = build(con, list(enumerate(["normal"] * 5)))
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    assert adjacent.with_tiered_status(bars, {}, DAYS) is adjacent


def test_engine_fills_are_attributed_to_provisional_and_adjacent_origins(con):
    # Day 2 has no observation; days 0/1/3/4 are normal. The day-1 buy fills on
    # an adjacent-close band (normal status, missing pre_close); the day-2 sell
    # fills on a provisional band carried forward from the day-1 observation.
    observe(con, [(0, "normal"), (1, "normal"), (3, "normal"), (4, "normal")])
    con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    bars = {
        (b.symbol, b.trade_date): b
        for b in WarmResearchReadRepository(con).list_daily_bars(
            start_date=DAYS[0], end_date=DAYS[-1], adjust_type="none", symbols=[SYMBOL],
            enrich_price_limits=False,
        )
    }
    stored = StatusAudit(con, {SYMBOL: DAYS}, {}, Decimal(2), stored_quotes=bars)
    adjacent = stored.with_adjacent_closes(bars, {}, DAYS)
    scenario = adjacent.with_tiered_status(bars, {}, DAYS)
    signals = [
        TargetWeightSignal(DAYS[0], SYMBOL, Decimal(1)),
        TargetWeightSignal(DAYS[1], SYMBOL, Decimal(0)),
    ]
    result = DailyEventBacktestEngine(
        initial_cash=Decimal(100000), tradability_policy=scenario,
    ).run(bars=list(bars.values()), execution_calendar={SYMBOL: DAYS}, signals=signals)
    base = DailyEventBacktestEngine(initial_cash=Decimal(100000)).run(
        bars=list(bars.values()), execution_calendar={SYMBOL: DAYS}, signals=signals,
    )
    report = scenario.report(bars, base, result)
    assert [t.trade_date for t in result.trades] == [DAYS[1], DAYS[2]]
    assert report["fill_band_origins"]["provisional_status"] == 1
    assert report["fill_band_origins"]["adjacent_close"] == 1
    assert report["blocked_attempts"] == {}
    assert report["scenario_policy"] == TIERED_STATUS_POLICY
    assert adjacent.evidence["scenario_policy"] == ADJACENT_SCENARIO_VERSION


def test_incomplete_lineage_observation_is_not_usable_evidence(con):
    observe(con, [(0, "normal")])
    con.execute(
        "INSERT INTO control.market.security_status_event VALUES (?,?,'normal','baostock',NULL)",
        [SYMBOL, DAYS[1]],
    )
    stored, bars = build(con, [])
    scenario = tiered(stored, bars)
    # Day 1 has an observation but incomplete lineage -> unknown. It is also
    # the most recent observation for day 2, so the fail-closed lookback does
    # not skip past it to the clean day-0 evidence.
    assert scenario.status[SYMBOL, DAYS[1]] == "unknown"
    assert scenario.status[SYMBOL, DAYS[2]] == "unknown"