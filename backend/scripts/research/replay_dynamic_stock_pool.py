"""Read-only #89–94 control and historical stock-pool replay. Run from backend/."""

import argparse
import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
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
from app.backtest.stock_grid import StockSessionGrid
from app.backtest.stock_scenario import ExDateEvent, StockReplayScenario, UnsettledStockAction
from app.market.price_limit import derive_price_limits
from app.portfolio import PortfolioConstraints
from app.repositories.market import IndustryInterval, resolve_industries_by_date
from app.repositories.research_read import WarmResearchReadRepository
from app.repositories.warm_layer import WarmLayerStore
from app.services.training_factor_selector import TrainingSelectionPolicy
from app.strategies import FactorScoreSpec
from scripts.factors.backfill_warm_factors import KNOWN_FACTORS
from scripts.research.continuous_stock_replay import (
    FEE_RATES,
    StockWindow,
    continuous_signal_paths,
    continuous_summary,
    validate_signal_paths,
    validate_windows,
)
from scripts.research.dynamic_stock_universe import (
    VERSION,
    SelectionPath,
    append_decisions,
    build_history,
    daily_ics,
    select_window,
)
from scripts.research.stock_status_audit import STATUS_POLICY, StatusAudit

# Default to the original pinned parent so the archived #89-94 replay stays
# byte-for-byte reproducible. New releases are opted into with --release-tag.
DEFAULT_RELEASE_TAG = "20261021-1800"
# Not a release selector: this is the ``warm-<BASELINE>`` data_version of the
# reference runs and the provenance anchor of the archived factor release.
BASELINE = "20261024-selfevo-seg2022-ext16"
CAPITAL = Decimal("1000000")


@dataclass(frozen=True)
class ReplayInputs:
    quotes: Mapping[tuple[str, date], SimpleNamespace]
    calendar: Mapping[str, Sequence[date]]
    marks: Mapping[tuple[str, date], SimpleNamespace]
    events: dict[date, dict[str, ExDateEvent]]
    industries: Mapping[date, Mapping[str, str]]
    audit: StatusAudit | None = None
    suspended_days: frozenset[tuple[str, date]] = frozenset()
    grid: StockSessionGrid | None = None


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def warm_daily_bar_view(store: WarmLayerStore, release_tag: str) -> str:
    """Reuse WarmLayerStore's generated view instead of re-implementing its rules.

    ``connect()`` builds the UNION ALL + ``__release_rank`` + three-key QUALIFY
    dedup view for the whole parent chain (including checkpoint physical layers
    and differing column sets). We take the exact CREATE VIEW statement from
    that Parquet-only connection and execute it on the replay connection, so
    the replay keeps its own 5GB / threads=4 configuration and never ATTACHes
    the control plane a second time.
    """
    with store.connect(release_tag=release_tag, attach_control=False) as warm:
        row = warm.execute(
            "SELECT sql FROM duckdb_views() "
            "WHERE schema_name='market' AND view_name='daily_bar'"
        ).fetchone()
    if row is None or not row[0]:
        raise ValueError(f"no warm daily_bar view for release {release_tag}")
    return row[0]


def verified_files(
    store: WarmLayerStore, release_tag: str, *, schema: str = "market"
) -> dict[str, str]:
    """Verify every Parquet file the warm view reads, across the entire lineage.

    The old helper checked only the 2022-2024 partitions of one release, while
    the view reads every partition of every physical layer in the chain. A
    checksum set smaller than the read set leaves ``market_sha256`` unable to
    attest to the actual inputs.
    """
    from app.database.shared_lake import logical_files

    globs = store.table_globs(schema, "daily_bar", release_tag)
    if not globs:
        raise ValueError(f"no warm daily_bar layers for release {release_tag}")
    files: dict[str, str] = {}
    historical = 0
    for layer in globs:
        tag = layer.parent.parent.name
        manifest_path = layer / "manifest.json"
        if not manifest_path.is_file():
            raise ValueError(f"missing warm manifest for {tag}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected = {
            "/".join(item["path"].replace("\\", "/").split("/")[-3:]): item["sha256"]
            for item in manifest["files"]
        }
        shared = logical_files(layer)
        paths = ([layer / key for key in sorted(shared)] if shared
                 else sorted(layer.rglob("*.parquet")))
        if {p.relative_to(layer).as_posix() for p in paths} != set(expected):
            raise ValueError(f"incomplete historical {schema} partitions in {tag}")
        for path in paths:
            key = path.relative_to(layer).as_posix()
            if shared:
                actual = shared[key][1]
            else:
                with path.open("rb") as fh:
                    actual = hashlib.file_digest(fh, "sha256").hexdigest()
            if actual != expected[key]:
                raise ValueError(f"{schema} checksum mismatch for {tag}/{key}")
            files[path.as_posix()] = actual
            historical += key.startswith(
                ("trade_year=2022/", "trade_year=2023/", "trade_year=2024/")
            )
    if not historical:
        raise ValueError(f"incomplete historical {schema} partitions")
    return files


def check_baseline_anchor(store: WarmLayerStore, release_tag: str) -> None:
    """Keep the archived #89-94 data_version anchored to the replay's lineage.

    ``BASELINE`` is not a release selector: it is the ``warm-<BASELINE>``
    data_version in ``baseline()`` and the archived factor release's parent.
    Parameterising it would make every reference run unresolvable. Only the
    warm fact source is parameterised; the old equality assertion becomes a
    lineage-membership assertion so checkpoint releases remain valid.
    """
    summary = json.loads(
        (store.release_path(BASELINE) / "export_summary.json").read_text(encoding="utf-8")
    )
    base = summary.get("base_release_tag")
    if not summary.get("all_ok") or not base:
        raise ValueError("unexpected baseline parent")
    if base not in store.release_dependencies(release_tag):
        raise ValueError("baseline anchor outside the warm release lineage")


def prepare_market(con, store: WarmLayerStore, release_tag: str, start: date, end: date):
    from scripts.research import lake_market

    check_baseline_anchor(store, release_tag)
    if lake_market.install(con, release_tag):
        set_market_dates(con, start, end)
        return
    con.execute("""
        ATTACH 'data/stock_master.duckdb' AS control (READ_ONLY);
        ATTACH 'data/research.duckdb' AS history (READ_ONLY);
        CREATE SCHEMA market;
        CREATE VIEW market.trading_calendar AS FROM control.market.trading_calendar;
        CREATE VIEW market.corporate_action AS FROM control.market.corporate_action;
        CREATE VIEW security AS FROM control.market.security;
    """)
    set_market_dates(con, start, end)
    con.execute(warm_daily_bar_view(store, release_tag))


def set_market_dates(con, start: date, end: date):
    """Use one pinned market connection for successive in-memory training panels."""
    con.execute(f"""
        CREATE OR REPLACE TEMP VIEW actions AS FROM market.corporate_action
            WHERE ex_date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}';
        CREATE OR REPLACE TEMP VIEW sessions AS
            SELECT trade_date, row_number() OVER (ORDER BY trade_date) AS seq
            FROM market.trading_calendar WHERE exchange='SH' AND is_open
              AND trade_date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'
    """)


def prepare(con, store: WarmLayerStore, release_tag: str):
    prepare_market(con, store, release_tag, date(2022, 1, 1), date(2024, 4, 23))
    return reference_days(con)


def reference_days(con):
    days = [
        r[0]
        for r in con.execute(
            "SELECT trade_date FROM market.trading_calendar WHERE exchange='SH' AND is_open "
            "AND trade_date BETWEEN '2022-05-05' AND '2024-04-23' ORDER BY 1"
        ).fetchall()
    ]
    if len(days) != 480 or len(set(days)) != 480:
        raise ValueError("incomplete or duplicated SH calendar")
    return days


def control_digest(con, start=date(2022, 1, 1), end=date(2024, 4, 23)):
    queries = [
        "SELECT exchange,trade_date,is_open FROM market.trading_calendar "
        f"WHERE trade_date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'",
        "SELECT symbol,security_type,list_date,delist_date FROM security",
        "SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio,"
        "rights_issue_ratio,rights_issue_price,split_ratio,source_name FROM actions",
        "SELECT symbol,effective_from,effective_to,industry,source_name "
        f"FROM control.market.security_industry_history WHERE effective_from<='{end.isoformat()}'",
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
    observed = bars if isinstance(bars, dict) else {(b.symbol, b.trade_date): b for b in bars}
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


def pit_suspended_days(con, symbols, start, end) -> frozenset[tuple[str, date]]:
    """PIT snapshot days on which a single security could not trade.

    These are point-in-time exchange states (suspension / post-delisting), not a
    current-value backfill. They only constrain the execution calendar: no bar
    is ever synthesized for a suspended session.
    """
    rows = con.execute(
        """
        SELECT DISTINCT symbol, trade_date
        FROM control.market.security_status_event
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
          AND status IN ('suspended', 'delisted')
        """,
        [sorted(symbols), start, end],
    ).fetchall()
    return frozenset((symbol, day) for symbol, day in rows)


def tradable_calendar(calendar, suspended):
    """Remove per-symbol suspended sessions; keep exchange-day order intact."""
    return {
        symbol: [day for day in days if (symbol, day) not in suspended]
        for symbol, days in calendar.items()
    }


def market_inputs(
    con, signals, test, *, audit_slippage_bps: Decimal | None = None,
    exclude_suspended: bool = False, defer_action_checks: bool = False,
) -> ReplayInputs:
    return _market_groups(
        con, [signals], test, audit_slippage_bps=audit_slippage_bps,
        exclude_suspended=exclude_suspended, defer_action_checks=defer_action_checks,
    )[0]


def stock_event(action) -> ExDateEvent:
    """Preserve exact terms only for an unambiguous single distribution or rights issue."""
    cash = action.cash_dividend or Decimal()
    bonus = action.bonus_share_ratio or Decimal()
    transfer = action.transfer_share_ratio or Decimal()
    rights = action.rights_issue_ratio or Decimal()
    price = action.rights_issue_price or Decimal()
    kind = "unsupported" if rights or action.split_ratio else action.action_type
    terms = None
    components = (cash, bonus, transfer, rights, price)
    valid = (
        bool((action.source_name or '').strip()) and not action.split_ratio
        and all(isinstance(x, Decimal) and x.is_finite() and x >= 0 for x in components)
    )
    if (
        valid and action.action_type == "rights_issue" and rights and price
        and not (cash or bonus or transfer)
    ):
        # Keep the legacy unsupported marker in every default audit.
        terms = (rights, price)
    return ExDateEvent(
        cash, bonus + transfer, kind, rights_terms=terms,
        share_components_checked=bool(
            valid and not (rights or price) and kind in {"mixed", "bonus_share"}
        ),
    )


def _market_groups(
    con, groups, test, *, audit_slippage_bps: Decimal | None,
    exclude_suspended: bool = False, defer_action_checks: bool = False,
) -> list[ReplayInputs]:
    """Read the union once. Account calendars, status evidence and exposures stay separate."""
    repo = WarmResearchReadRepository(con)
    members = [{s.symbol for s in signals} for signals in groups]
    if not members or not all(members) or not test:
        raise ValueError("stock replay requires signals and trading days")
    symbols = sorted(set.union(*members))
    bounds = dict(start_date=test[0], end_date=test[-1], symbols=symbols)
    bars = repo.list_daily_bars(**bounds, adjust_type="none", enrich_price_limits=False)
    calendar = repo.load_execution_calendar(**bounds)
    if any(days != test for days in calendar.values()):
        raise ValueError("stock exchange calendar differs from reference")
    suspended = (
        pit_suspended_days(con, symbols, test[0], test[-1])
        if exclude_suspended else frozenset()
    )
    if exclude_suspended:
        calendar = tradable_calendar(calendar, suspended)
        if any(not days for days in calendar.values()):
            raise ValueError("execution calendar is empty after PIT suspension filter")
    events = defaultdict(dict)
    by_key = {(b.symbol, b.trade_date): b for b in bars}
    if len(by_key) != len(bars):
        raise ValueError("duplicate trusted quote in stock replay")
    actions = repo.list_corporate_actions(**bounds)
    for a in actions:
        if a.symbol in events[a.ex_date] or a.ex_date not in calendar[a.symbol]:
            if defer_action_checks and a.ex_date in test:
                # The symbol union spans the entire period. Preserve an explicit
                # blocker for apply_at_open (held) and verify_execution (fills),
                # even when this name was only selected in a different month.
                events[a.ex_date][a.symbol] = ExDateEvent(Decimal(), Decimal(), "unsupported")
                continue
            raise ValueError(f"ambiguous ex date for {a.symbol} on {a.ex_date}")
        events[a.ex_date][a.symbol] = stock_event(a)
    calendars = [
        {s: days for s, days in calendar.items() if s in group} for group in members
    ]
    # Freeze each group's evidence on the original paired limits before enriching any bar.
    audits = [
        StatusAudit(con, cal, events, audit_slippage_bps, stored_quotes=by_key)
        if audit_slippage_bps is not None else None
        for cal in calendars
    ]
    for bar in bars:
        repo.enrich_bar_price_limits(bar)
    for a in actions:
        event = events[a.ex_date][a.symbol]
        bar = by_key.get((a.symbol, a.ex_date))
        # This parent stores the unadjusted previous close even on ex dates.
        # Rebuild inferred bands from the ex reference, never from a future close.
        if bar and bar.pre_close and event.kind in {"cash_dividend", "bonus_share", "mixed"}:
            reference = (bar.pre_close - event.cash_per_share) / (1 + event.extra_shares)
            bar.limit_up, bar.limit_down = derive_price_limits(
                reference.quantize(Decimal("0.01"), ROUND_HALF_UP),
                symbol=a.symbol,
                security_type="stock",
                special_treatment_status=bar.special_treatment_status,
                trade_date=a.ex_date,
            )
    keys = {(a.symbol, a.ex_date) for a in actions}
    marks = frozen_marks(by_key, calendar, keys)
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
    if len(members) == 1:
        industries = resolve_industries_by_date(intervals, test)
        return [ReplayInputs(by_key, calendar, marks, events, industries, audits[0], suspended)]

    inputs = []
    for group, cal, audit in zip(members, calendars, audits, strict=True):
        group_events = defaultdict(dict)
        for day, actions_by_symbol in events.items():
            for symbol, action in actions_by_symbol.items():
                if symbol in group:
                    group_events[day][symbol] = action
        inputs.append(ReplayInputs(
            {key: bar for key, bar in by_key.items() if key[0] in group},
            cal,
            {key: bar for key, bar in marks.items() if key[0] in group},
            group_events,
            resolve_industries_by_date({s: v for s, v in intervals.items() if s in group}, test),
            audit,
            frozenset(key for key in suspended if key[0] in group),
        ))
    return inputs


def engine(config, *, tradability_policy=None):
    limits = ("max_symbol_weight", "max_industry_weight", "cash_reserve_rate")
    return DailyEventBacktestEngine(
        initial_cash=CAPITAL,
        tradability_policy=tradability_policy,
        lot_size=config["lot_size"],
        fee_model=build_fee_model(
            fee_model_version=config["fee_model_version"],
            **{key: Decimal(config[key]) for key in FEE_RATES},
        ),
        portfolio_constraints=PortfolioConstraints(
            **{key: Decimal(config["portfolio_constraints"][key]) for key in limits}
        ),
    )


class UnresolvedStockMark(ValueError):
    """Actual stock exposure cannot be valued over a gap or past its lifetime."""


def verify_execution(con, result, marks, events, suspended_days=frozenset()):
    # Validate fills after replay. A full-session volume or closing price
    # must never determine which symbols to select at the preceding close.
    active = {(p.symbol, p.trade_date) for p in result.positions}
    fills = {(t.symbol, t.trade_date) for t in result.trades}
    exposed = active | fills
    if not exposed:
        return
    # An ambiguous ex day may also be absent from the factor panel. Report the
    # specific settlement blocker, never a successful fill or a generic gap.
    for s, d in sorted(fills):
        if s in events.get(d, {}) and events[d][s].kind not in {
            "cash_dividend", "bonus_share", "mixed"
        }:
            raise UnsettledStockAction(f"execution on unsupported ex date for {s} on {d}")
    # The eligibility proof needs only actual symbol/day pairs. Transferring
    # their Cartesian envelope can materialize millions of unrelated rows.
    symbols, days = zip(*sorted(exposed), strict=True)
    eligible = set(
        con.execute(
            """
            SELECT p.symbol, p.trade_date FROM panel p
            JOIN (SELECT unnest(?) AS symbol, unnest(?) AS trade_date) e
            USING (symbol, trade_date)
            """,
            [list(symbols), list(days)],
        ).fetchall()
    )
    if not fills.issubset(eligible) or not fills.isdisjoint(marks):
        raise ValueError("execution without an eligible trusted stock bar")
    missing = active - eligible
    if not missing:
        return
    lifetime = {
        s: (start, end)
        for s, start, end in con.execute(
            """
        SELECT symbol,list_date,delist_date FROM security WHERE symbol IN (SELECT unnest(?))
    """,
            [sorted({s for s, _ in missing})],
        ).fetchall()
    }
    for symbol, day in sorted(missing, key=lambda key: (key[1], key[0])):
        start, end = lifetime[symbol]
        if (symbol, day) in suspended_days and start and start <= day and (not end or day < end):
            # PIT suspension: the engine carries the last observed close instead
            # of inventing a suspended bar. No execution is allowed on this day.
            continue
        if (symbol, day) not in marks or not start or day < start or (end and day >= end):
            raise UnresolvedStockMark(f"unsupported held mark for {symbol} on {day}")


def replay(
    con, config, signals, inputs, tax=Decimal(0), *, use_plan_quantities=False,
    tradability_policy=None, stress=None,
):
    if (stress is not None or inputs.grid is not None) and (
        use_plan_quantities is not True or not isinstance(tradability_policy, StatusAudit)
        or not isinstance(inputs.audit, StatusAudit) or tradability_policy.provisional_keys
        or tradability_policy.slippage != Decimal(config["slippage_bps"]) / 10000
        or (stress is not None and stress.adjustments)
    ):
        raise ValueError("execution stress requires a fresh, audited plan-quantity replay")
    if inputs.grid and (
        inputs.grid.quotes is not inputs.quotes or inputs.grid.marks is not inputs.marks
        or getattr(inputs.audit, "grid", None) is not inputs.grid
        or getattr(tradability_policy, "grid", None) is not inputs.grid
    ):
        raise ValueError("stock grid detached from its execution evidence")
    result = engine(config, tradability_policy=tradability_policy).run(
        bars=inputs.grid or [*inputs.quotes.values(), *inputs.marks.values()],
        signals=signals,
        execution_calendar=inputs.calendar,
        stock_scenario=StockReplayScenario(
            inputs.events, inputs.industries, tax, use_plan_quantities=use_plan_quantities,
            stress=stress,
        ),
    )
    if any(
        t.trade_date <= t.signal_date or (t.symbol, t.trade_date) in inputs.marks
        for t in result.trades
    ):
        raise ValueError("execution date or missing-quote violation")
    verify_execution(con, result, inputs.marks, inputs.events, inputs.suspended_days)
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


def _check_baseline_limits(result, quotes):
    missing = 0
    for trade in result.trades:
        bar = quotes[trade.symbol, trade.trade_date]
        if (bar.limit_down is not None and trade.fill_price < bar.limit_down) or (
            bar.limit_up is not None and trade.fill_price > bar.limit_up
        ):
            raise ValueError(f"modeled fill outside inferred limits: {trade}")
        if bar.limit_down is None or bar.limit_up is None:
            missing += 1
    return missing


def _continuous_report(result, windows, inputs, *, terms, missing_limits):
    # Treat the entire account as one curve, including the first P&L of each refit.
    details = continuous_summary(result, windows)
    curve = combined([result])
    held = {(p.symbol, p.trade_date) for p in result.positions}
    days = curve.trade_dates
    return dict(
        group=terms["group"],
        sizing=terms["sizing"],
        dividend_tax=terms["dividend_tax"],
        days=len(days),
        trades=len(result.trades),
        total=curve.total_return,
        annual=curve.annualized_return,
        drawdown=curve.maximum_drawdown,
        sharpe=curve.sharpe_ratio,
        two_sided_turnover=curve.turnover_rate,
        explicit_fees=curve.total_commission,
        changed=terms["changed"],
        fills_missing_limits=missing_limits,
        missing_marks=sorted(held & inputs.marks.keys()),
        unknown_industry=sum(s not in inputs.industries[d] for s, d in held),
        held_actions=sum(
            (s, prior) in held for prior, d in zip(days, days[1:], strict=False)
            for s in inputs.events.get(d, {})
        ),
        signals_sha256=terms["signals_sha256"],
        equity_sha256=digest(curve.total_equity),
        **details,
    )


def compare_continuous(
    con, windows, days, first_reset, *, status_audit=False, first_audited_reset=None,
):
    validate_windows(windows, days)
    return _compare_paths(
        con, windows, days, first_reset, continuous_signal_paths(con, windows),
        status_audit=status_audit, first_audited_reset=first_audited_reset,
    )


def _compare_paths(
    con, windows, days, first_reset, paths, *, status_audit, first_audited_reset,
):
    config = windows[0].config
    reset_picks = selected([s for w in windows for s in w.reset_signals])
    reports = []
    groups = _market_groups(
        con, [paths[False], paths[True]], days, exclude_suspended=True,
        audit_slippage_bps=Decimal(config["slippage_bps"]) if status_audit else None,
    )
    for label, buffer in (("continuous_top20", False), ("continuous_top20_keep40", True)):
        signals = paths[buffer]
        inputs = groups.pop(0)
        signals_hash = digest(signals)
        changed = len(selected(signals) - reset_picks)
        scenarios = [(True, Decimal(0)), (True, Decimal("0.20"))]
        if not buffer:
            # Change only account continuity before changing lot sizing.
            scenarios.insert(0, (False, Decimal(0)))
        for use_plan, tax in scenarios:
            terms = dict(
                group=label, sizing="plan_quantity" if use_plan else "legacy_weight",
                dividend_tax=tax, changed=changed, signals_sha256=signals_hash,
            )
            result = replay(con, config, signals, inputs, tax, use_plan_quantities=use_plan)
            if not use_plan and (
                result.equity_curve[:len(windows[0].days)] != first_reset.equity_curve
            ):
                raise ValueError("continuous Top 20 differs from first reset window")
            report = _continuous_report(
                result, windows, inputs, terms=terms,
                missing_limits=_check_baseline_limits(result, inputs.quotes),
            )
            if status_audit:
                if inputs.audit is None:
                    raise ValueError("missing status audit for continuous replay")
                constrained = replay(
                    con, config, signals, inputs, tax, use_plan_quantities=use_plan,
                    tradability_policy=inputs.audit,
                )
                if not use_plan and first_audited_reset is not None and (
                    constrained.equity_curve[:len(windows[0].days)]
                    != first_audited_reset.equity_curve
                ):
                    raise ValueError("audited continuous Top 20 differs from first audited reset")
                # Check the scenario's own paired bands, including ST and ex-date rules.
                evidence = inputs.audit.report(inputs.quotes, result, constrained)
                audit = _continuous_report(
                    constrained, windows, inputs, terms=terms, missing_limits=0,
                )
                audit.update(
                    **evidence, research_only=True, pit_verified=False, tradability_verified=False,
                    survivorship_bias_resolved=False, status_policy=STATUS_POLICY,
                    baseline_equity_sha256=report["equity_sha256"],
                    total_delta=audit["total"] - report["total"],
                    drawdown_delta=audit["drawdown"] - report["drawdown"],
                    trades_sha256=digest(constrained.trades),
                    execution_events_sha256=digest(constrained.execution_events),
                )
                report["status_audit"] = {**audit, "audit_sha256": digest(audit)}
            reports.append(report)
        # Release this group's private maps before running the next account.
        del inputs
    return reports


def run(con, *, continuous=False, status_audit=False, release_tag=DEFAULT_RELEASE_TAG):
    store = WarmLayerStore()
    files = verified_files(store, release_tag)
    days = prepare(con, store, release_tag)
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
                warm_release_tag=release_tag,
                market_sha256=digest(files),
                control_sha256=identity,
                evidence_sha256=digest({k: list(v.items()) for k, v in evidence.items()}),
            )
        )
    )
    groups = {"reference": [], "dynamic": [], "tax20": []}
    audits = []
    if status_audit:
        groups["dynamic_status_audit"] = []
    windows = []
    paths = {buffer: SelectionPath(buffer) for buffer in (False, True)} if continuous else {}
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
        reset = SelectionPath()
        sizes = append_decisions(
            con, selection.selected_specs, dates, config["top_n"], [reset, *paths.values()]
        )
        signals = reset.signals
        if continuous:
            windows.append(StockWindow(config, test, dates, selection.selected_specs, signals))
        inputs = market_inputs(
            con, signals, test, exclude_suspended=True,
            audit_slippage_bps=Decimal(config["slippage_bps"]) if status_audit else None,
        )
        current = replay(con, config, signals, inputs)
        taxed = replay(con, config, signals, inputs, Decimal("0.20"))
        groups["reference"].append(control)
        groups["dynamic"].append(current)
        groups["tax20"].append(taxed)
        extra = {}
        if status_audit:
            if inputs.audit is None:
                raise ValueError("missing status audit for reset replay")
            constrained = replay(con, config, signals, inputs, tradability_policy=inputs.audit)
            report = inputs.audit.report(inputs.quotes, current, constrained)
            audits.append(report)
            groups["dynamic_status_audit"].append(constrained)
            extra["status_audit"] = {**report, **summary(constrained)}
        marks, events, industries = inputs.marks, inputs.events, inputs.industries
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
                    **extra,
                ),
                default=str,
            ),
            flush=True,
        )
    reports = []
    if continuous:
        validate_windows(windows, days[120:])
        reports = _compare_paths(
            con, windows, days[120:], groups["dynamic"][0], validate_signal_paths(windows, paths),
            status_audit=status_audit,
            first_audited_reset=groups["dynamic_status_audit"][0] if status_audit else None,
        )
    if files != verified_files(store, release_tag) or control_digest(con) != identity:
        raise ValueError("market inputs changed during replay")
    for label, results in groups.items():
        curve = combined(results)
        extra = {}
        if label == "dynamic_status_audit":
            original = combined(groups["dynamic"])
            extra = dict(
                research_only=True,
                pit_verified=False,
                tradability_verified=False,
                status_policy=STATUS_POLICY,
                baseline="dynamic",
                total_delta=curve.total_return - original.total_return,
                drawdown_delta=curve.maximum_drawdown - original.maximum_drawdown,
                audit_sha256=digest(audits),
            )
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
                    **extra,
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
    parser.add_argument(
        "--status-audit", "--status-aware", action="store_true",
        help="Compare exact-day status and price bands on reset and requested continuous runs.",
    )
    parser.add_argument(
        "--release-tag", default=DEFAULT_RELEASE_TAG,
        help="Warm-layer release whose parent chain supplies market.daily_bar "
             "(default: the original pinned parent).",
    )
    args = parser.parse_args()
    with duckdb.connect(
        config={
            "threads": 4,
            "memory_limit": "5GB",
            "max_temp_directory_size": "0B",
        }
    ) as connection:
        run(
            connection, continuous=args.continuous, status_audit=args.status_audit,
            release_tag=args.release_tag,
        )
