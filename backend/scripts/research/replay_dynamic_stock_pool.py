"""Read-only #89–94 control and historical stock-pool replay. Run from backend/."""

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import asdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import SimpleNamespace

import duckdb

from app.backtest import (
    ENGINE_VERSION,
    BacktestPerformanceAnalyzer,
    DailyEventBacktestEngine,
    TargetWeightSignal,
    build_fee_model,
)
from app.backtest.curve_stitch import stitch_equity_curves, window_cost_summary_from_trades
from app.backtest.rebalance import select_rebalance_dates
from app.backtest.stock_scenario import ExDateEvent, StockReplayScenario
from app.market.price_limit import derive_price_limits
from app.portfolio import PortfolioConstraints
from app.repositories.market import IndustryInterval, resolve_industries_by_date
from app.repositories.research_read import WarmResearchReadRepository
from app.services.training_factor_selector import TrainingSelectionPolicy
from app.strategies import FactorScoreSpec
from scripts.factors.backfill_warm_factors import KNOWN_FACTORS
from scripts.research.continuous_stock_replay import (
    FEE_RATES,
    StockWindow,
    continuous_signals,
    continuous_summary,
    validate_windows,
)
from scripts.research.dynamic_stock_universe import (
    VERSION,
    build_history,
    daily_ics,
    decisions,
    select_window,
)

PARENT = Path("data/warm/exported/20261021-1800/market/daily_bar")
BASELINE = "20261024-selfevo-seg2022-ext16"
CAPITAL = Decimal("1000000")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def verified_files() -> dict[str, str]:
    manifest = json.loads((PARENT / "manifest.json").read_text(encoding="utf-8"))
    expected = {
        "/".join(item["path"].replace("\\", "/").split("/")[-3:]): item["sha256"]
        for item in manifest["files"]
    }
    files = {}
    for path in sorted(PARENT.glob("trade_year=202[234]/**/*.parquet")):
        key = path.relative_to(PARENT).as_posix()
        with path.open("rb") as fh:
            actual = hashlib.file_digest(fh, "sha256").hexdigest()
        if actual != expected.get(key):
            raise ValueError(f"market checksum mismatch for {key}")
        files[path.as_posix()] = actual
    if not files or len(files) != sum(
        key.startswith(("trade_year=2022/", "trade_year=2023/", "trade_year=2024/"))
        for key in expected
    ):
        raise ValueError("incomplete historical market partitions")
    return files


def prepare(con, files):
    summary = json.loads(
        (PARENT.parents[2] / BASELINE / "export_summary.json").read_text(encoding="utf-8")
    )
    if not summary["all_ok"] or summary["base_release_tag"] != PARENT.parents[1].name:
        raise ValueError("unexpected baseline parent")
    con.execute("""
        ATTACH 'data/stock_master.duckdb' AS control (READ_ONLY);
        ATTACH 'data/research.duckdb' AS history (READ_ONLY);
        CREATE SCHEMA market;
        CREATE VIEW market.trading_calendar AS FROM control.market.trading_calendar;
        CREATE VIEW market.corporate_action AS FROM control.market.corporate_action;
        CREATE VIEW security AS FROM control.market.security;
        CREATE VIEW actions AS FROM market.corporate_action
            WHERE ex_date BETWEEN '2022-01-01' AND '2024-04-23';
        CREATE VIEW sessions AS
            SELECT trade_date, row_number() OVER (ORDER BY trade_date) AS seq
            FROM market.trading_calendar WHERE exchange='SH' AND is_open
              AND trade_date BETWEEN '2022-01-01' AND '2024-04-23'
    """)
    con.read_parquet(list(files)).create_view("daily_partitions")
    con.execute("CREATE VIEW market.daily_bar AS FROM daily_partitions")
    days = [
        r[0]
        for r in con.execute(
            "SELECT trade_date FROM sessions WHERE trade_date>='2022-05-05' ORDER BY 1"
        ).fetchall()
    ]
    if len(days) != 480 or len(set(days)) != 480:
        raise ValueError("incomplete or duplicated SH calendar")
    return days


def control_digest(con):
    queries = [
        "SELECT exchange,trade_date,is_open FROM market.trading_calendar "
        "WHERE trade_date BETWEEN '2022-01-01' AND '2024-04-23'",
        "SELECT symbol,security_type,list_date,delist_date FROM security",
        "SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio,"
        "rights_issue_ratio,rights_issue_price,split_ratio,source_name FROM actions",
        "SELECT symbol,effective_from,effective_to,industry,source_name "
        "FROM control.market.security_industry_history WHERE effective_from<='2024-04-23'",
        "SELECT id,parameters FROM history.strategy.backtest_run WHERE id BETWEEN 89 AND 94",
    ]
    return digest([digest(con.execute(q + " ORDER BY ALL").fetchall()) for q in queries])


def baseline(con, run_id: int, train: list[date], test: list[date]):
    row = con.execute(
        """
        SELECT parameters FROM history.strategy.backtest_run
        WHERE id=? AND status='success' AND data_version=?
    """,
        [run_id, "warm-" + BASELINE],
    ).fetchone()
    if not row:
        raise ValueError(f"missing reference run #{run_id}")
    config = json.loads(row[0])
    original = [
        FactorScoreSpec(
            f["factor_name"], f["factor_version"], Decimal(f["weight"]), f["higher_is_better"]
        )
        for f in config["factor_specs"]
    ]
    policy = TrainingSelectionPolicy()
    expected = {
        "training_start_date": str(train[0]),
        "training_end_date": str(train[-1]),
        "start_date": str(test[0]),
        "end_date": str(test[-1]),
        "allowed_security_types": ["stock"],
        "top_n": 20,
        "signal_lag": 1,
        "rebalance_rule": "every_n_trading_days",
        "rebalance_interval": 20,
        "engine_version": ENGINE_VERSION,
        "execution_adjust_type": "none",
        "selection_policy": {**policy.to_snapshot(), "config_hash": policy.config_hash(original)},
        "coverage_ratio": None,
        "minimum_score": None,
        "invested_weight": "1",
        "minimum_score_policy": "always_fully_invested",
        "weighting_mode": "equal_weight_fully_invested",
        "portfolio_constraints": {
            "max_symbol_weight": "0.20",
            "max_industry_weight": "0.40",
            "cash_reserve_rate": "0.05",
            "security_type_budgets": None,
            "enforcement_mode": "proportional_scale",
        },
    }
    mismatch = [key for key, value in expected.items() if config[key] != value]
    if (
        mismatch
        or Decimal(config["initial_cash"]) != CAPITAL
        or sorted(s.factor_name for s in original) != sorted(KNOWN_FACTORS)
    ):
        raise ValueError(f"unexpected reference contract #{run_id}: {mismatch}")
    candidates = [
        FactorScoreSpec(s.factor_name, VERSION, s.weight, s.higher_is_better) for s in original
    ]
    signals = [
        TargetWeightSignal(
            date.fromisoformat(s["signal_date"]), s["symbol"], Decimal(s["target_weight"])
        )
        for s in config["signals"]
    ]
    return config, candidates, signals


def frozen_marks(bars, calendar, action_keys):
    """A missing quote has no execution. Carry the prior observed mark for at most 2 days."""
    observed = {(b.symbol, b.trade_date): b for b in bars}
    marks = {}
    for symbol, days in calendar.items():
        prior, gap = None, 0
        for day in days:
            key = symbol, day
            if key in observed:
                prior, gap = observed[key].close, 0
                continue
            gap += 1
            if prior is None or gap > 2 or key in action_keys:
                prior = None
                continue
            marks[key] = SimpleNamespace(
                symbol=symbol,
                trade_date=day,
                open=prior,
                close=prior,
                security_type="stock",
                adjust_type="none",
                is_suspended=True,
            )
    return marks


def market_inputs(con, signals, test):
    repo = WarmResearchReadRepository(con)
    symbols = sorted({s.symbol for s in signals})
    bounds = dict(start_date=test[0], end_date=test[-1], symbols=symbols)
    bars = repo.list_daily_bars(**bounds, adjust_type="none")
    calendar = repo.load_execution_calendar(**bounds)
    if any(days != test for days in calendar.values()):
        raise ValueError("stock exchange calendar differs from reference")
    events = defaultdict(dict)
    by_key = {(b.symbol, b.trade_date): b for b in bars}
    actions = repo.list_corporate_actions(**bounds)
    for a in actions:
        if a.symbol in events[a.ex_date] or a.ex_date not in calendar[a.symbol]:
            raise ValueError(f"ambiguous ex date for {a.symbol} on {a.ex_date}")
        kind = "unsupported" if a.rights_issue_ratio or a.split_ratio else a.action_type
        event = ExDateEvent(
            a.cash_dividend or Decimal(),
            (a.bonus_share_ratio or Decimal()) + (a.transfer_share_ratio or Decimal()),
            kind,
        )
        events[a.ex_date][a.symbol] = event
        bar = by_key.get((a.symbol, a.ex_date))
        # This parent stores the unadjusted previous close even on ex dates.
        # Rebuild inferred bands from the ex reference, never from a future close.
        if bar and bar.pre_close and kind in {"cash_dividend", "bonus_share", "mixed"}:
            reference = (bar.pre_close - event.cash_per_share) / (1 + event.extra_shares)
            bar.limit_up, bar.limit_down = derive_price_limits(
                reference.quantize(Decimal("0.01"), ROUND_HALF_UP),
                symbol=a.symbol,
                security_type="stock",
                special_treatment_status=bar.special_treatment_status,
                trade_date=a.ex_date,
            )
    keys = {(a.symbol, a.ex_date) for a in actions}
    marks = frozen_marks(bars, calendar, keys)
    intervals = defaultdict(list)
    for symbol, start, end, industry in con.execute(
        """
        SELECT symbol,effective_from,effective_to,industry
        FROM control.market.security_industry_history WHERE symbol IN (SELECT unnest(?))
        ORDER BY symbol, effective_from
    """,
        [symbols],
    ).fetchall():
        intervals[symbol].append(IndustryInterval(start, end, industry))
    industries = resolve_industries_by_date(intervals, test)
    return bars, calendar, marks, events, industries


def engine(config):
    limits = ("max_symbol_weight", "max_industry_weight", "cash_reserve_rate")
    return DailyEventBacktestEngine(
        initial_cash=CAPITAL,
        lot_size=config["lot_size"],
        fee_model=build_fee_model(
            fee_model_version=config["fee_model_version"],
            **{key: Decimal(config[key]) for key in FEE_RATES},
        ),
        portfolio_constraints=PortfolioConstraints(
            **{key: Decimal(config["portfolio_constraints"][key]) for key in limits}
        ),
    )


def verify_execution(con, result, marks, events):
    # Validate fills after replay. A full-session volume or closing price
    # must never determine which symbols to select at the preceding close.
    active = {(p.symbol, p.trade_date) for p in result.positions}
    fills = {(t.symbol, t.trade_date) for t in result.trades}
    exposed = active | fills
    if not exposed:
        return
    symbols = sorted({s for s, _ in exposed})
    days = [d for _, d in exposed]
    eligible = set(
        con.execute(
            """
        SELECT symbol, trade_date FROM panel
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
    """,
            [symbols, min(days), max(days)],
        ).fetchall()
    )
    if fills - eligible or fills & set(marks):
        raise ValueError("execution without an eligible trusted stock bar")
    if any(
        events[d][s].kind not in {"cash_dividend", "bonus_share", "mixed"}
        for s, d in fills
        if s in events.get(d, {})
    ):
        raise ValueError("execution on unsupported ex date")
    lifetime = {
        s: (start, end)
        for s, start, end in con.execute(
            """
        SELECT symbol,list_date,delist_date FROM security WHERE symbol IN (SELECT unnest(?))
    """,
            [symbols],
        ).fetchall()
    }
    for symbol, day in active - eligible:
        start, end = lifetime[symbol]
        if (symbol, day) not in marks or not start or day < start or (end and day >= end):
            raise ValueError(f"unsupported held mark for {symbol} on {day}")


def replay(con, config, signals, inputs, tax=Decimal(0), *, use_plan_quantities=False):
    bars, calendar, marks, events, industries = inputs
    result = engine(config).run(
        bars=bars + list(marks.values()),
        signals=signals,
        execution_calendar=calendar,
        stock_scenario=StockReplayScenario(
            events, industries, tax, use_plan_quantities=use_plan_quantities
        ),
    )
    if any(
        t.trade_date <= t.signal_date or (t.symbol, t.trade_date) in marks for t in result.trades
    ):
        raise ValueError("execution date or missing-quote violation")
    verify_execution(con, result, marks, events)
    return result


def summary(result):
    perf = BacktestPerformanceAnalyzer().analyze_equity(
        initial_cash=CAPITAL, equities=[p.total_equity for p in result.equity_curve]
    )
    return dict(asdict(perf), trades=len(result.trades), blocked=len(result.execution_events))


def combined(results):
    if not results or any(r.initial_cash != results[0].initial_cash for r in results):
        raise ValueError("expected windows with the same starting capital")
    return stitch_equity_curves(
        [[(p.trade_date, p.total_equity) for p in r.equity_curve] for r in results],
        [
            window_cost_summary_from_trades(r.trades, sum(t.commission for t in r.trades))
            for r in results
        ],
        results[0].initial_cash,
    )


def check_control(con, run_id, result):
    archived = con.execute(
        """
        SELECT trade_date, total_equity FROM history.strategy.backtest_equity
        WHERE run_id=? ORDER BY trade_date
    """,
        [run_id],
    ).fetchall()
    if len(archived) != 60 or any(
        p.trade_date != day or abs(p.total_equity - value) > Decimal("0.0001")
        for (day, value), p in zip(archived, result.equity_curve, strict=True)
    ):
        raise ValueError(f"reference curve mismatch for #{run_id}")


def selected(signals):
    return {(s.signal_date, s.symbol) for s in signals if s.target_weight > 0}


def compare_continuous(con, windows, days, first_reset):
    validate_windows(windows, days)
    reset_picks = selected([s for w in windows for s in w.reset_signals])
    reports = []
    for label, buffer in (("continuous_top20", False), ("continuous_top20_keep40", True)):
        signals = continuous_signals(con, windows, rank_buffer=buffer)
        inputs = market_inputs(con, signals, days)
        bars, _, marks, events, industries = inputs
        quotes = {(b.symbol, b.trade_date): b for b in bars}
        scenarios = [(True, Decimal(0)), (True, Decimal("0.20"))]
        if not buffer:
            # Change only account continuity before changing lot sizing.
            scenarios.insert(0, (False, Decimal(0)))
        for use_plan, tax in scenarios:
            result = replay(
                con, windows[0].config, signals, inputs, tax, use_plan_quantities=use_plan
            )
            if not use_plan and (
                result.equity_curve[:len(windows[0].days)] != first_reset.equity_curve
            ):
                raise ValueError("continuous Top 20 differs from first reset window")
            missing_limits = 0
            for trade in result.trades:
                bar = quotes[trade.symbol, trade.trade_date]
                if (
                    bar.limit_down is not None and trade.fill_price < bar.limit_down
                ) or (bar.limit_up is not None and trade.fill_price > bar.limit_up):
                    raise ValueError(f"modeled fill outside inferred limits: {trade}")
                if bar.limit_down is None or bar.limit_up is None:
                    missing_limits += 1
            details = continuous_summary(result, windows)
            # A single unbroken curve. Never rebase the first day of a later window.
            curve = combined([result])
            held = {(p.symbol, p.trade_date) for p in result.positions}
            reports.append(dict(
                group=label,
                sizing="plan_quantity" if use_plan else "legacy_weight",
                dividend_tax=tax,
                days=len(days),
                trades=len(result.trades),
                total=curve.total_return,
                annual=curve.annualized_return,
                drawdown=curve.maximum_drawdown,
                sharpe=curve.sharpe_ratio,
                two_sided_turnover=curve.turnover_rate,
                explicit_fees=curve.total_commission,
                changed=len(selected(signals) - reset_picks),
                fills_missing_limits=missing_limits,
                missing_marks=sorted(held & set(marks)),
                unknown_industry=sum(s not in industries[d] for s, d in held),
                held_actions=sum(
                    (s, prior) in held for prior, d in zip(days, days[1:], strict=False)
                    for s in events.get(d, {})
                ),
                signals_sha256=digest(signals),
                equity_sha256=digest(curve.total_equity),
                **details,
            ))
    return reports


def run(con, *, continuous=False):
    files = verified_files()
    days = prepare(con, files)
    identity = control_digest(con)
    build_history(con)
    evidence = daily_ics(con, days[0], days[-61])
    print(
        json.dumps(
            dict(
                research_only=True,
                pit_verified=False,
                survivorship_bias_resolved=False,
                factor_version=VERSION,
                market_sha256=digest(files),
                control_sha256=identity,
                evidence_sha256=digest({k: list(v.items()) for k, v in evidence.items()}),
            )
        )
    )
    groups = {"reference": [], "dynamic": [], "tax20": []}
    windows = []
    for i, run_id in enumerate(range(89, 95)):
        train = days[60 * i : 60 * i + 120]
        test = days[60 * i + 120 : 60 * i + 180]
        config, candidates, old = baseline(con, run_id, train, test)
        control = replay(con, config, old, market_inputs(con, old, test))
        check_control(con, run_id, control)
        selection = select_window(candidates, evidence, train)
        dates = sorted(
            select_rebalance_dates(
                test, rule=config["rebalance_rule"], interval=config["rebalance_interval"]
            )
        )
        signals, sizes = decisions(con, selection.selected_specs, dates, config["top_n"])
        if continuous:
            windows.append(StockWindow(config, test, dates, selection.selected_specs, signals))
        inputs = market_inputs(con, signals, test)
        current = replay(con, config, signals, inputs)
        taxed = replay(con, config, signals, inputs, Decimal("0.20"))
        groups["reference"].append(control)
        groups["dynamic"].append(current)
        groups["tax20"].append(taxed)
        _, _, marks, events, industries = inputs
        held = {(p.symbol, p.trade_date): p.quantity for p in current.positions}
        exposed = [
            (s, d, event.kind, qty, event.cash_per_share, event.extra_shares)
            for prior, d in zip(test, test[1:], strict=False)
            for s, event in events.get(d, {}).items()
            if (qty := held.get((s, prior)))
        ]
        print(
            json.dumps(
                dict(
                    run_id=run_id,
                    start=test[0],
                    end=test[-1],
                    pool=sizes,
                    factors={s.factor_name: s.higher_is_better for s in selection.selected_specs},
                    selection_sha256=digest(selection.summary()),
                    changed=len(selected(signals) - selected(old)),
                    signals_sha256=digest(signals),
                    reference=summary(control),
                    dynamic=summary(current),
                    actions=exposed,
                    missing_marks=sorted(set(held) & set(marks)),
                    unknown_industry=sum(s not in industries[d] for s, d in held),
                ),
                default=str,
            ),
            flush=True,
        )
    reports = (
        compare_continuous(con, windows, days[120:], groups["dynamic"][0]) if continuous else []
    )
    if files != verified_files() or control_digest(con) != identity:
        raise ValueError("market inputs changed during replay")
    for label, results in groups.items():
        curve = combined(results)
        print(
            json.dumps(
                dict(
                    group=label,
                    days=len(curve.trade_dates),
                    trades=sum(len(r.trades) for r in results),
                    total=curve.total_return,
                    annual=curve.annualized_return,
                    drawdown=curve.maximum_drawdown,
                    sharpe=curve.sharpe_ratio,
                    equity_sha256=digest(curve.total_equity),
                ),
                default=str,
            )
        )
    for report in reports:
        print(json.dumps(report, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--continuous", action="store_true",
        help="Also compare uninterrupted Top 20 and Top 20 with a rank-40 retention buffer.",
    )
    args = parser.parse_args()
    with duckdb.connect(
        config={
            "threads": 4,
            "memory_limit": "5GB",
            "max_temp_directory_size": "0B",
        }
    ) as connection:
        run(connection, continuous=args.continuous)
