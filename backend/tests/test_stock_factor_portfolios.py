from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest.stock_scenario import UnsettledStockAction
from app.strategies import FactorScoreSpec
from scripts.research import (
    compare_stock_candidate_risk as risk,
    compare_stock_factor_portfolios as replay,
    stock_training_labels as lab,
)
from scripts.research.continuous_stock_replay import FEE_RATES
from scripts.research.dynamic_stock_universe import VERSION, build_history

DAYS = [date(2020, 1, 1) + timedelta(days=i) for i in range(380)]
D = Decimal
CANDIDATES = [FactorScoreSpec(n, VERSION) for n in ["volatility_20", "volatility_5", "momentum_20"]]
CONFIG = dict(
    factor_specs=[],
    top_n=20,
    rebalance_interval=20,
    lot_size=100,
    portfolio_constraints={},
    fee_model_version="a_share_cost_v1",
    **dict.fromkeys(FEE_RATES, "0.001"),
)


def test_groups_have_one_vote_without_changing_membership_or_direction():
    names = sorted(lab.VOLATILITY) + ["beta_60", "momentum_20"]
    specs = [FactorScoreSpec(n, VERSION, higher_is_better=i % 2 == 0) for i, n in enumerate(names)]
    weighted = lab.group_weights(specs)
    assert [s.weight for s in weighted] == [1, 1, 1, 3, 3]
    assert [s.higher_is_better for s in weighted] == [s.higher_is_better for s in specs]
    assert all(s.weight == 1 for s in specs)
    assert lab.group_weights(specs[2:]) == specs[2:]
    with pytest.raises(ValueError, match="unit"):
        lab.group_weights(weighted)


def test_non_overlapping_grid_excludes_future_labels_even_when_precomputed():
    train = DAYS[:260]
    grid = lab.grid(train, "open20")
    assert len(grid) == 12
    assert grid[0] == (DAYS[18], DAYS[19], DAYS[39])
    assert grid[-1] == (DAYS[238], DAYS[239], DAYS[259])
    assert all(a[2] == b[1] for a, b in zip(grid, grid[1:], strict=False))
    assert lab.grid(train, "matched")[-1] == (DAYS[238], DAYS[238], DAYS[239])
    assert lab.grid(train, "intraday")[-1] == (DAYS[258], DAYS[259], DAYS[259])
    series = {t: D("-.1") - D(i % 2) / 10 for i, (t, _, _) in enumerate(grid)}
    data = {"open20": {s.factor_name: series for s in CANDIDATES}}
    result = lab.fit(CANDIDATES, data, train, lab.Trial("open20"))
    assert len(result[0]) == 3 and all(not s.higher_is_better for s in result[0])
    assert set(result[1]["observations"].values()) == {12}
    series[DAYS[258]] = D("1")  # Next refit only, exit after today's training cutoff.
    assert lab.fit(CANDIDATES, data, train, lab.Trial("open20")) == result
    for t, _, _ in grid[:3]:
        del series[t]
    assert lab.fit(CANDIDATES, data, train, lab.Trial("open20"))[1]["gate"] == "exit"


def test_adjusted_open_and_identical_membership_for_matched_returns():
    with duckdb.connect() as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE sessions AS SELECT DATE '2020-01-01'+i::INT trade_date,i seq
              FROM range(22) t(i);
            CREATE TABLE security AS SELECT symbol,'stock' security_type,
              DATE '2019-01-01' list_date,NULL::DATE delist_date
              FROM (VALUES ('A'),('B'),('C')) t(symbol);
            CREATE TABLE market.daily_bar AS
              SELECT symbol,trade_date,security_type,'trusted' quality_status,
                     'none' adjust_type,false is_suspended,false is_suspect,
                     CASE WHEN symbol='A' AND seq=21 THEN 6
                          WHEN symbol='B' AND seq=1 THEN 11 ELSE 10 END AS open,
                     CASE WHEN symbol='A' AND seq=1 THEN 9 ELSE 10 END AS close,
                     100 volume,1000 amount FROM sessions CROSS JOIN security
              WHERE NOT(symbol='C' AND seq=5);
            CREATE TABLE actions AS SELECT 'A' symbol, DATE '2020-01-03' ex_date,
              0 cash_dividend,1 bonus_share_ratio,0 transfer_share_ratio,0 rights_issue_ratio,
              0 rights_issue_price,0 split_ratio,'bonus_share' action_type;
        """)
        build_history(con, break_ambiguous_actions=True, include_label_bars=True)
        con.execute("UPDATE panel SET ret_1d=ascii(symbol) WHERE seq=0")
        assert (
            con.execute(
                "SELECT adjusted_open FROM label_bars WHERE symbol='A' AND seq=21"
            ).fetchone()[0]
            == 12
        )
        a, counts = lab.alternative_ics(con, "open20", DAYS[:1])
        b, other = lab.alternative_ics(con, "matched", DAYS[:1])
        _, intraday = lab.alternative_ics(con, "intraday", DAYS[:1])
        assert counts == other == [(DAYS[0], 2)]
        assert intraday == [(DAYS[0], 3)]
        assert a["ret_1d"][DAYS[0]] == -1 and b["ret_1d"][DAYS[0]] == 1
        with pytest.raises(ValueError, match="missing training label"):
            lab.alternative_ics(con, "open20", [DAYS[1]])


def test_paths_keep_separate_weights_exits_and_short_tail():
    evidence = {
        "close1": {
            s.factor_name: {d: D(".1") + D(i % 2) / 10 for i, d in enumerate(DAYS[:65])}
            for s in CANDIDATES
        }
    }
    for series in evidence["close1"].values():
        series[DAYS[120]] = D(".1")
    trials = {k: v for k, v in lab.SUITES["portfolio"].items() if k != "intraday"}
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT unnest AS trade_date, i::VARCHAR AS symbol,
              i::DECIMAL AS volatility_5,i::DECIMAL AS volatility_20,(60-i)::DECIMAL AS momentum_20
              FROM unnest(?) CROSS JOIN range(60) t(i)
        """,
            [DAYS],
        )
        paths = replay.make_paths(con, DAYS[:230], 120, CONFIG, CANDIDATES, evidence, trials)
    for name, (path, windows, decisions) in paths.items():
        n = trials[name].top_n
        assert [len(w.days) for w in windows] == [60, 50]
        assert [w["gate"] for w in decisions] == ["pass", "exit"]
        assert len([s for s in path.signals if s.target_weight > 0]) == 3 * n
        assert (
            len([s for s in path.signals if not s.target_weight and s.signal_date == DAYS[180]])
            == n
        )
        assert not path.previous and windows[0].config["top_n"] == n
    assert CONFIG["top_n"] == 20
    assert paths["vol_group"][2][0]["weights"]["momentum_20"] == 2


def test_fee_stress_is_independent_from_doubling_and_capacity_uses_both_sides():
    config = {**CONFIG, "slippage_bps": "2", "min_commission": "5"}
    doubled, tax = replay.cost_terms(config, "double")
    assert tax == 0 and doubled["slippage_bps"] == "4" and doubled["min_commission"] == "10"
    assert all(D(doubled[k]) == D(config[k]) * 2 for k in FEE_RATES)
    stressed, tax = replay.cost_terms(config, "stress")
    assert tax == D(".2") and stressed["slippage_bps"] == "10" and stressed["min_commission"] == "5"
    assert config["slippage_bps"] == "2"
    trade = SimpleNamespace(symbol="A", trade_date=DAYS[0], quantity=100, fill_price=D(10))
    with duckdb.connect() as con:
        con.execute(
            "CREATE TABLE label_bars AS SELECT 'A' symbol, ? trade_date, 100000 amount", [DAYS[0]]
        )
        assert replay.capacity(con, [trade, trade]) == dict(
            symbol_days=1, peak=D(".02"), over_one_percent=1
        )
        con.execute("DELETE FROM label_bars")
        with pytest.raises(ValueError, match="participation"):
            replay.capacity(con, [trade])


def test_delisted_holdings_block_the_first_unpriced_day_even_when_suspended():
    result = SimpleNamespace(
        positions=[SimpleNamespace(symbol="A", trade_date=d) for d in reversed(DAYS[:3])],
        trades=[],
    )
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel(symbol VARCHAR,trade_date DATE);
            CREATE TABLE security AS SELECT 'A' symbol, DATE '2019-01-01' list_date,
                DATE '2020-01-02' delist_date;
        """)
        gaps = frozenset(("A", d) for d in DAYS[:3])
        with pytest.raises(replay.replay.UnresolvedStockMark, match="A on 2020-01-02"):
            replay.replay.verify_execution(con, result, {}, {}, gaps)
        result.positions = [result.positions[-1]]
        replay.replay.verify_execution(con, result, {}, {}, gaps)


def test_neighbor_lookbacks_share_test_dates_and_do_not_change_the_260_day_fit():
    evidence = {
        "close1": {
            s.factor_name: {d: D(".1") + D(i % 2) / 10 for i, d in enumerate(DAYS)}
            for s in CANDIDATES
        }
    }
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT unnest trade_date,i::VARCHAR symbol,
                i::DECIMAL volatility_5,i::DECIMAL volatility_20,(60-i)::DECIMAL momentum_20
            FROM unnest(?) CROSS JOIN range(60) t(i)
        """,
            [DAYS],
        )
        paths = replay.make_paths(
            con, DAYS, 280, CONFIG, CANDIDATES, evidence, lab.SUITES["stability"]
        )
        control = replay.make_paths(
            con, DAYS[20:], 260, CONFIG, CANDIDATES, evidence, {"c": lab.Trial("close1")}
        )
    assert paths["long_daily"] == control["c"]
    for name, (_, windows, decisions) in paths.items():
        length = lab.SUITES["stability"][name].train_days
        assert [len(w.days) for w in windows] == [60, 40]
        assert decisions[0]["train"] == [DAYS[280 - length], DAYS[279]]
        assert decisions[0]["test"] == [DAYS[280], DAYS[339]]
        assert set(decisions[0]["observations"].values()) == {length - 1}
    assert paths["long_group"][2][0]["fit_sha256"] != paths["long_daily"][2][0]["fit_sha256"]


def test_exchange_scope_replaces_only_non_eligible_targets_and_exits_its_own_picks():
    evidence = {
        s.factor_name: {d: D(".1") + D(i % 2) / 10 for i, d in enumerate(DAYS[:65])}
        for s in CANDIDATES
    }
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT unnest trade_date,
                i::VARCHAR || CASE i%3 WHEN 0 THEN '.BJ' WHEN 1 THEN '.SZ' ELSE '.SH' END symbol,
                i::DECIMAL volatility_5,i::DECIMAL volatility_20,i::DECIMAL momentum_20
            FROM unnest(?) CROSS JOIN range(60) t(i)
            """,
            [DAYS],
        )
        paths, check = risk.scope_paths(con, DAYS, CONFIG, CANDIDATES, evidence)
    assert paths["candidate"][2] == paths["sh_sz"][2]
    assert [w["gate"] for w in paths["sh_sz"][2]] == ["pass", "exit"]
    assert check["original_targets"] == 60 and check["affected_dates"] == 3
    assert check["removed_by_suffix"] == {"BJ": check["replaced_targets"]}
    picks = {}
    for name, (path, _, _) in paths.items():
        picks[name] = {s.symbol for s in path.signals if s.signal_date == DAYS[260]}
        assert len(picks[name]) == 20
        assert {s.symbol for s in path.signals if s.target_weight == 0} == picks[name]
    assert picks["candidate"] - picks["sh_sz"] == {
        s for s in picks["candidate"] if s.endswith(".BJ")
    }
    assert all(s.endswith((".SH", ".SZ")) for s in picks["sh_sz"])


def test_rejected_and_unsettled_accounts_cannot_win_or_contaminate_other_costs(monkeypatch):
    win = SimpleNamespace(config=CONFIG, days=DAYS[:20])
    blocked = replay.evaluate(None, SimpleNamespace(signals=[]), [win])
    assert all("blocked" in b for b in blocked.values())
    policy = SimpleNamespace(
        evidence={"sha": "x"}, report=lambda *a: dict(blocked_attempts={"x": 1})
    )
    audit = SimpleNamespace(with_adjacent_closes=lambda *args: policy)
    inputs = SimpleNamespace(audit=audit, quotes={}, events={}, suspended_days=set())
    monkeypatch.setattr(replay.replay, "market_inputs", lambda *args, **kwargs: inputs)

    def run(_, terms, *args, **kwargs):
        assert kwargs["tradability_policy"].slippage == D(terms["slippage_bps"]) / 10000
        if terms["slippage_bps"] == "10":
            raise UnsettledStockAction("unknown distribution")
        return SimpleNamespace(trades=[], execution_events=[])

    monkeypatch.setattr(replay.replay, "replay", run)
    results = replay.evaluate(None, SimpleNamespace(signals=["a"]), [win])
    assert results["stress"]["blocked"] == "unknown distribution"
    assert results["double"]["blocked"] == "no fills"
    assert results["double"]["status_audit"]["blocked_attempts"] == {"x": 1}
    assert results["stress"]["dividend_tax"] == D(".2")
    assert results["stress"]["status_audit"] == {"sha": "x"}
    assert "blocked" in replay.paired({"reports": results}, {"reports": blocked}, "double")
    audit.evidence = {"sha": "stored"}
    audit.report = lambda *a: dict(blocked_attempts={"limits:missing_reference": 2})
    path = SimpleNamespace(signals=["a"])
    paired = replay.evaluate(None, path, [win], scenarios=("stored", "adjacent"))
    assert paired["stored"]["fees"] == paired["adjacent"]["fees"]
    assert paired["stored"]["blocked"] == "no fills"
    assert paired["stored"]["status_audit"]["blocked_attempts"] == {"limits:missing_reference": 2}
    assert paired["adjacent"]["status_audit"]["blocked_attempts"] == {"x": 1}
    with pytest.raises(ValueError, match="stored bands"):
        replay.evaluate(None, path, [win], scenarios=("stored",), checked_conflicts={})
    with pytest.raises(ValueError, match="distinct"):
        replay.evaluate(None, path, [win], scenarios=("stored", "stored"))
    policy.report = lambda *a: dict(blocked_attempts={"status:unknown": 1})
    policy.unknown_targets = lambda _: dict(attempts=1, targets=1, details=[dict(attempts=[{}])])
    reports = replay.evaluate(None, SimpleNamespace(signals=["a"]), [win], attribution_windows={})
    row = risk.compact(dict(reduced=0, accounts={"candidate": dict(accepted=1, reports=reports)}))
    assert row["accounts"]["candidate"]["adjacent"] == dict(
        blocked="no fills", unknown_status=dict(targets=1, attempts=1)
    )
    policy.unknown_targets = lambda _: dict(attempts=1, targets=1, details=[])
    with pytest.raises(ValueError, match="unreconciled unknown"):
        replay.evaluate(None, SimpleNamespace(signals=["a"]), [win], attribution_windows={})


def test_pairing_compares_identical_windows_and_separates_gate_disagreement():
    def account(gate, ret):
        return dict(
            windows=[dict(test=DAYS[:2], gate=gate)],
            reports={
                "adjacent": dict(
                    periods=[dict(start=DAYS[0], end=DAYS[1], net_return=ret)],
                    total=ret,
                    drawdown=D("-.1"),
                    two_sided_turnover=D(2),
                )
            },
        )

    a, b = account("pass", D("-.02")), account("exit", D("-.01"))
    result = replay.paired(a, b, "adjacent")
    assert result["counts"] == {"win": 1, "pass/exit": 1}
    assert result["total_delta"] == D(".01")
    b["windows"][0]["test"] = DAYS[1:3]
    with pytest.raises(ValueError, match="unpaired"):
        replay.paired(a, b, "adjacent")


def test_length_comparison_requires_same_test_grid_and_unchanged_warmup_targets():
    baseline = dict(signals_sha256="a", reports={k: {"blocked": "no fills"} for k in replay.COSTS})
    short = dict(test_sha256="days", accounts={"plain": baseline})
    long = dict(
        test_sha256="other",
        accounts={"long_daily": baseline},
        extended_history_control={"signals_sha256": "b"},
    )
    with pytest.raises(ValueError, match="different test calendars"):
        replay.compare_lengths(short, long)
    long["test_sha256"] = "days"
    assert "blocked" in replay.compare_lengths(short, long)
    long["extended_history_control"]["signals_sha256"] = "a"
    assert all("blocked" in item for item in replay.compare_lengths(short, long).values())


def test_extended_history_uses_original_120_day_window(monkeypatch):
    def inspect(con, days, length, config, candidates, evidence, trials):
        assert days == DAYS[140:] and length == 120
        assert trials == {"plain": lab.Trial("close1")}
        return {"plain": (SimpleNamespace(signals=[]), [], [{"gate": "exit"}])}

    monkeypatch.setattr(replay, "make_paths", inspect)
    assert replay.short_control(None, DAYS, CONFIG, CANDIDATES, {})["accepted"] == 0


def test_trial_identity_and_compact_reports_preserve_gates_and_blocked_status():
    daily, held = lab.Trial("close1"), lab.Trial("open20")
    assert daily.contract(120)["exit"] == "close_t+1"
    assert held.contract(260)["exit"] == "open_t+21"
    assert lab.Trial("matched").contract(260)["contiguous_through"] == 21
    report = {
        "accounts": {
            "intraday": {
                "accepted": 0,
                "reports": {"adjacent": {"blocked": "no fills", "dividend_tax": 0}},
            }
        }
    }
    assert replay.compact(report) == {
        "intraday": {"accepted": 0, "adjacent": {"blocked": "no fills"}}
    }
