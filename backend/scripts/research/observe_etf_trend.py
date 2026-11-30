"""Observe the frozen 510300 paired shadow portfolios and record timely plans."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from typing import Any

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.cash_dividend import ResearchCashDividendLedger
from app.backtest.engine import BacktestResult, ResearchOpeningOrderPolicy
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.backtest.tradability import AShareTradabilityPolicy
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from app.utils.trading_session import SHANGHAI, session_settle_at
from scripts.ingest.advance_510300_research_market import (
    DATASET,
    NOTICE_SOURCE,
    PRICE_FIELDS,
    SINA_SOURCE,
    TENCENT_SOURCE,
    _records,
    check_announcements,
)
from scripts.ingest.collect_510300_research_evidence import canonical_evidence
from scripts.ingest.review_510300_cash_distribution import approved_distributions
from scripts.research.challenge_etf_trend import (
    END,
    ETF_TICK,
    INITIAL_CASH,
    LOWER_WEIGHT,
    REVIEW_INTERVAL,
    START,
    SYMBOL,
    WINDOW,
    etf_dividends,
    trend_signals,
    with_etf_limits,
)

PROTOCOL = "510300_trend30_forward_v1"
BASELINE_SHA = "cb38902ab53250495c928281b3a4c9dcab484fb4bfa967017230abb04839692e"
RECEIPT_DIR = Path("data/research_observations/510300_20261121")
CHECKPOINTS = (60, 252)
RISK_LIMIT = Decimal("0.30")
SLIPPAGE_BPS = Decimal(15)
AUCTION_START = time(9, 15)
MAX_RECEIPT_BYTES = 8192


@dataclass(frozen=True)
class BarEvidence:
    published_at: datetime
    comparison_id: int
    vendor_hashes: tuple[str, str]
    notice_hash: str


@dataclass(frozen=True)
class DistributionEvidence:
    published_at: datetime
    disclosed_on: date
    archive_hash: str


@dataclass(frozen=True)
class ObservationWindow:
    now: datetime
    through: date
    all_sessions: list[date]
    sessions: list[date]
    entry_by_review: dict[date, date]
    cohort: list[date]
    bars: list[SimpleNamespace]
    actions: list[SimpleNamespace]

    @property
    def market_gap(self) -> dict:
        expected = set(self.sessions)
        found = {bar.trade_date for bar in self.bars}
        if found == expected and len(self.bars) == len(self.sessions):
            return {}
        return {"missing_dates": sorted(expected - found),
                "unexpected_dates": sorted(found - expected)}


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _implementation_digest(fee_model: object, *additional_components: object) -> str:
    components = (
        DailyEventBacktestEngine, ResearchCashDividendLedger, BacktestPerformanceAnalyzer,
        AShareTradabilityPolicy, type(fee_model), WarmResearchReadRepository,
        _build_market_snapshot, session_settle_at, trend_signals, check_announcements,
        canonical_evidence, approved_distributions, observe, *additional_components,
    )
    backend = Path(__file__).resolve().parents[2]
    paths = {Path(inspect.getfile(component)).resolve() for component in components}
    sources = {path.relative_to(backend).as_posix(): _digest(path.read_bytes()) for path in paths}
    return _digest(_json(sources))


def _deadline(entry_date: date) -> datetime:
    return datetime.combine(entry_date, AUCTION_START, tzinfo=SHANGHAI)


def _snapshot(bars: list, actions: list, calendar: list[date], through: date) -> dict:
    return _build_market_snapshot(
        symbols=[SYMBOL], start_date=START, end_date=through,
        bars=[bar for bar in bars if bar.trade_date <= through],
        corporate_actions=[event for event in actions if event.ex_date <= through],
        execution_calendar={SYMBOL: [day for day in calendar if day <= through]},
    )


def _read_receipt(
    path: Path, plan: dict, available_at: datetime, entry_date: date, now: datetime,
) -> str | None:
    try:
        with path.open("rb") as stream:
            contents = stream.read(MAX_RECEIPT_BYTES + 1)
    except FileNotFoundError:
        return None
    try:
        if len(contents) > MAX_RECEIPT_BYTES:
            raise ValueError("receipt exceeds size cap")
        receipt = json.loads(contents)
        stamp = datetime.fromisoformat(receipt["recorded_at"])
        if stamp.utcoffset() is None or not (
            available_at <= stamp < _deadline(entry_date) and stamp <= now
        ):
            raise ValueError("receipt timestamp lies outside the decision window")
        if _json(receipt["plan"]) != _json(plan):
            raise ValueError("receipt plan conflicts with current evidence")
    except (TypeError, ValueError, KeyError) as error:
        raise ValueError(f"invalid decision receipt {path.name}: {error}") from error
    return _digest(contents)


def _record_receipt(path: Path, plan: dict, available_at: datetime, entry_date: date) -> str:
    stamp = datetime.now(SHANGHAI)
    if not available_at <= stamp < _deadline(entry_date):
        raise ValueError("the receipt window is closed")
    existing = _read_receipt(path, plan, available_at, entry_date, stamp)
    if existing is not None:
        return existing
    contents = _json({"plan": plan, "recorded_at": stamp.isoformat()})
    if len(contents) > MAX_RECEIPT_BYTES:
        raise ValueError("decision receipt exceeds size cap")
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, prefix=".decision-", delete=False)
    staging = Path(stream.name)
    try:
        with stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        if datetime.now(SHANGHAI) >= _deadline(entry_date):
            raise ValueError("the receipt window closed before publication")
        try:
            os.link(staging, path)
        except FileExistsError:
            existing = _read_receipt(path, plan, available_at, entry_date, datetime.now(SHANGHAI))
            if existing is None:
                raise ValueError("decision receipt disappeared during publication") from None
            return existing
    finally:
        staging.unlink()
    return _digest(contents)


def _bar_availability(
    connection: duckdb.DuckDBPyConnection, last_date: date, now: datetime,
) -> dict[date, BarEvidence]:
    rows = connection.execute(
        """
        SELECT m.trade_date, r.imported_at, p.imported_at, m.updated_at, c.id,
               s.row_hash, t.row_hash, n.row_hash,
               TRY_CAST(json_extract_string(bs.request_params, '$.observed_at_utc') AS TIMESTAMPTZ),
               TRY_CAST(json_extract_string(bt.request_params, '$.observed_at_utc') AS TIMESTAMPTZ),
               TRY_CAST(json_extract_string(bn.request_params, '$.observed_at_utc') AS TIMESTAMPTZ),
               EXISTS (
                   SELECT 1 FROM raw.vendor_snapshot v JOIN raw.import_batch b ON v.batch_id = b.id
                   WHERE v.dataset = n.dataset AND b.status = 'success'
                     AND json_extract_string(v.raw_payload, '$.symbol') = m.symbol
                     AND json_extract_string(v.raw_payload, '$.end') = CAST(m.trade_date AS VARCHAR)
                     AND TRY_CAST(json_extract_string(
                         b.request_params, '$.observed_at_utc'
                     ) AS TIMESTAMPTZ) <= ?
                     AND (
                         (v.source_name = s.source_name AND v.id > s.id)
                         OR (v.source_name = t.source_name AND v.id > t.id)
                         OR (v.source_name = n.source_name AND v.id > n.id
                             AND json_extract_string(v.raw_payload, '$.rows[0].status') =
                                 'requires_event_review')
                     )
               ) AS unreconciled_revision,
               c.created_at, s.raw_payload, t.raw_payload, n.raw_payload,
               m.open, m.high, m.low, m.close, m.volume, m.amount
        FROM market.daily_bar m
        LEFT JOIN raw.daily_bar r ON m.selected_raw_id = r.id
          AND m.symbol = r.symbol AND m.trade_date = r.trade_date
          AND m.adjust_type = r.adjust_type AND m.source_name = r.source_name
          AND r.security_type = 'etf' AND r.source_name = ?
          AND (m.open, m.high, m.low, m.close, m.volume, m.amount) =
              (r.open, r.high, r.low, r.close, r.volume, r.amount)
        LEFT JOIN market.daily_bar_source_compare c ON c.raw_id_a = r.id
          AND c.symbol = m.symbol AND c.trade_date = m.trade_date AND c.adjust_type = 'none'
          AND c.source_a = r.source_name AND c.source_b = ?
          AND NOT c.is_conflict AND m.source_count >= 2
        LEFT JOIN raw.daily_bar p ON p.id = c.raw_id_b AND p.source_name = c.source_b
          AND p.symbol = r.symbol AND p.trade_date = r.trade_date
          AND p.adjust_type = r.adjust_type AND p.security_type = 'etf'
          AND (r.open, r.high, r.low, r.close) = (p.open, p.high, p.low, p.close)
        LEFT JOIN raw.vendor_snapshot s ON s.id =
          TRY_CAST(json_extract_string(r.raw_payload, '$.quote_receipt_id') AS BIGINT)
          AND s.dataset = ? AND s.source_name = r.source_name
          AND json_extract_string(s.raw_payload, '$.symbol') = m.symbol
          AND json_extract_string(s.raw_payload, '$.end') = CAST(m.trade_date AS VARCHAR)
          AND LEFT(json_extract_string(s.raw_payload, '$.rows[0].date'), 10) =
              CAST(m.trade_date AS VARCHAR)
        LEFT JOIN raw.vendor_snapshot t ON t.id =
          TRY_CAST(json_extract_string(p.raw_payload, '$.quote_receipt_id') AS BIGINT)
          AND t.dataset = ? AND t.source_name = p.source_name
          AND json_extract_string(t.raw_payload, '$.symbol') = m.symbol
          AND json_extract_string(t.raw_payload, '$.end') = CAST(m.trade_date AS VARCHAR)
          AND json_extract_string(t.raw_payload, '$.rows[0][0]') = CAST(m.trade_date AS VARCHAR)
        LEFT JOIN raw.vendor_snapshot n ON n.id =
          TRY_CAST(json_extract_string(r.raw_payload, '$.notice_receipt_id') AS BIGINT)
          AND n.id = TRY_CAST(json_extract_string(p.raw_payload, '$.notice_receipt_id') AS BIGINT)
          AND n.dataset = ? AND n.source_name = ?
          AND json_extract_string(n.raw_payload, '$.symbol') = m.symbol
          AND json_extract_string(n.raw_payload, '$.rows[0].through') =
            CAST(m.trade_date AS VARCHAR)
          AND json_extract_string(n.raw_payload, '$.rows[0].status') = 'checked_no_unreviewed_event'
        LEFT JOIN raw.import_batch bs ON s.batch_id = bs.id AND bs.status = 'success'
          AND s.row_hash = json_extract_string(bs.request_params, '$.response_sha256')
        LEFT JOIN raw.import_batch bt ON t.batch_id = bt.id AND bt.status = 'success'
          AND t.row_hash = json_extract_string(bt.request_params, '$.response_sha256')
        LEFT JOIN raw.import_batch bn ON n.batch_id = bn.id AND bn.status = 'success'
          AND n.row_hash = json_extract_string(bn.request_params, '$.response_sha256')
        WHERE m.symbol = ? AND m.adjust_type = 'none' AND m.quality_status = 'trusted'
          AND m.is_suspect IS NOT TRUE AND m.trade_date > ? AND m.trade_date <= ?
        ORDER BY m.trade_date
        """,
        [now, SINA_SOURCE, TENCENT_SOURCE, DATASET, DATASET, DATASET, NOTICE_SOURCE,
         SYMBOL, END, last_date],
    ).fetchall()
    observed = {}
    reviewed_by_path = None
    for row in rows:
        day, imported, peer_imported, published, comparison_id, left, right, notice = row[:8]
        captured = row[8:11]
        if row[11]:
            raise ValueError(
                f"later ETF provider or announcement evidence requires review on {day}"
            )
        compared = row[12]
        if day in observed or not all((comparison_id, left, right, notice, *captured)) or not (
            imported is not None and peer_imported is not None and published is not None
            and compared is not None
            and session_settle_at(day) <= min(captured) <= max(captured)
            <= min(imported, peer_imported) <= max(imported, peer_imported)
            <= compared <= published <= now
        ):
            raise ValueError(f"dual-source ETF and notice evidence is unavailable on {day}")
        documents = [json.loads(payload) for payload in row[13:16]]
        if any(
            _digest(canonical_evidence(document)) != digest
            for document, digest in zip(documents, (left, right, notice), strict=True)
        ):
            raise ValueError(f"archived ETF evidence checksum mismatch on {day}")
        approvals = documents[2]["rows"][0].get("reviewed_distributions", [])
        if approvals:
            if reviewed_by_path is None:
                reviewed_by_path = {
                    item["path"]: item
                    for item in approved_distributions(connection, END, now, None).values()
                }
            if any(
                item != reviewed_by_path.get(item["path"])
                or date.fromisoformat(item["date"]) > day
                or datetime.fromisoformat(item["available_at"]) > captured[2]
                for item in approvals
            ):
                raise ValueError(f"approved distribution differs from the daily evidence on {day}")
        primary, _ = _records(day, documents[0]["rows"][0], documents[1]["rows"][0])
        if tuple(getattr(primary, field) for field in PRICE_FIELDS) != row[16:]:
            raise ValueError(f"archived ETF quotes differ from selected market row on {day}")
        observed[day] = BarEvidence(published.astimezone(UTC), comparison_id, (left, right), notice)
    return observed


def _action_availability(
    connection: duckdb.DuckDBPyConnection, last_date: date, now: datetime,
) -> dict[date, DistributionEvidence]:
    return {
        ex_date: DistributionEvidence(
            datetime.fromisoformat(item["available_at"]), date.fromisoformat(item["date"]),
            item["issuer_sha256"],
        )
        for ex_date, item in approved_distributions(connection, END, now, last_date).items()
    }


def _opening_plan(
    result: BacktestResult, engine: DailyEventBacktestEngine, signal: TargetWeightSignal,
    entry_date: date, bar: Any,
) -> dict:
    for saved in result.frozen_opening_orders:
        if saved.signal_date == signal.signal_date:
            return asdict(saved)
    # The prefix ends at the decision close. Build its intent with calendar only.
    point = result.equity_curve[-1]
    if point.trade_date != signal.signal_date:
        raise ValueError("past decision is missing its frozen order")
    held = next((
        position.quantity for position in reversed(result.positions)
        if position.trade_date == signal.signal_date and position.symbol == SYMBOL
    ), 0)
    return asdict(engine._freeze_opening_order(
        signal, entry_date, bar, point.total_equity, held, point.cash, price_tick=ETF_TICK,
    ))


def _read_observation_window(
    connection: duckdb.DuckDBPyConnection, now: datetime,
) -> ObservationWindow:
    if now.utcoffset() is None:
        raise ValueError("observation requires a timezone-aware clock")
    now = now.astimezone(SHANGHAI)
    day = now.date()
    through = day if now >= session_settle_at(day) else day - timedelta(days=1)
    if through < END:
        raise ValueError("the historical baseline has not settled")
    repo = WarmResearchReadRepository(connection)
    all_sessions = repo.load_execution_calendar(
        symbols=[SYMBOL], start_date=START, end_date=date.max,
    )[SYMBOL]
    entry_by_review = {
        all_sessions[index]: all_sessions[index + 1]
        for index in range(WINDOW - 1, len(all_sessions) - 1, REVIEW_INTERVAL)
        if all_sessions[index] > END
    }
    entry = next(iter(entry_by_review.values()), None)
    cohort = [day for day in all_sessions if entry and day >= entry][:CHECKPOINTS[-1]]
    if len(cohort) == CHECKPOINTS[-1]:
        through = min(through, cohort[-1])
    if through > all_sessions[-1]:
        raise ValueError("the trusted observation calendar does not reach the as-of date")
    sessions = [day for day in all_sessions if day <= through]
    inputs = dict(symbols=[SYMBOL], start_date=START, end_date=through)
    bars = repo.list_daily_bars(**inputs, adjust_type="none", enrich_price_limits=False)
    actions = repo.list_corporate_actions(**inputs)
    baseline = _snapshot(bars, actions, sessions, END)
    if baseline["sha256"] != BASELINE_SHA:
        raise ValueError("the frozen historical market snapshot changed")
    return ObservationWindow(now, through, all_sessions, sessions, entry_by_review, cohort,
                             bars, actions)


def observe(
    connection: duckdb.DuckDBPyConnection, *, now: datetime, receipt_dir: Path = RECEIPT_DIR,
    record: bool = False,
) -> dict:
    window = _read_observation_window(connection, now)
    now, through = window.now, window.through
    bars, actions, sessions = window.bars, window.actions, window.sessions
    entry_by_review, cohort = window.entry_by_review, window.cohort
    fee = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=SLIPPAGE_BPS,
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    implementation = _implementation_digest(fee)
    report = {
        "protocol": PROTOCOL, "as_of": now, "symbol": SYMBOL, "initial_cash": INITIAL_CASH,
        "baseline_sha256": BASELINE_SHA, "target_weight": LOWER_WEIGHT, "risk_limit": RISK_LIMIT,
        "implementation_sha256": implementation,
        "slippage_bps": SLIPPAGE_BPS, "checkpoints": CHECKPOINTS,
        "scheduled_first_review": next(iter(entry_by_review), None),
        "scheduled_first_open": next(iter(entry_by_review.values()), None),
        "calendar_through": window.all_sessions[-1],
        "completed_shadow_sessions": 0, "precommitted_shadow_sessions": 0,
        "observation_kind": "daily_bar_shadow",
        "dividend_coverage": "dual_notice_check_and_archived_events",
    }
    if gap := window.market_gap:
        if record:
            raise ValueError("cannot record a decision across an incomplete trusted bar prefix")
        return {
            **report, "status": "market_data_gap", **gap,
            "completed_shadow_sessions": None, "precommitted_shadow_sessions": None,
        }
    if any(bar.security_type != "etf" for bar in bars):
        raise ValueError("trusted observation rows must describe an ETF")
    bar_publication = _bar_availability(connection, sessions[-1], now)
    action_publication = _action_availability(connection, sessions[-1], now)
    dividends = etf_dividends(actions, expected_count=None)
    amounts = {event.ex_date: event.cash_per_share for event in dividends}
    prepared = with_etf_limits(bars, amounts)
    signals = [signal for signal in trend_signals(prepared, amounts, weight=LOWER_WEIGHT)
               if signal.signal_date in entry_by_review and entry_by_review[signal.signal_date]
               in cohort]
    if not signals:
        if record:
            raise ValueError("no settled scheduled forward decision is available to record")
        return {**report, "status": "waiting_for_first_review",
                "trusted_closes_through": sessions[-1], "forward_bars": len(bar_publication)}

    engine = DailyEventBacktestEngine(initial_cash=INITIAL_CASH, fee_model=fee)
    policy = ResearchOpeningOrderPolicy(require_price_limits=True, price_tick=ETF_TICK)
    controls = {
        "trend": {s.signal_date: s for s in signals},
        "rebalance": {s.signal_date: TargetWeightSignal(s.signal_date, SYMBOL, LOWER_WEIGHT)
                      for s in signals},
    }
    results = {name: engine.run(
        bars=prepared, signals=list(picks.values()), execution_calendar={SYMBOL: sessions},
        research_cash_dividends=dividends, research_opening_orders=policy,
    ) for name, picks in controls.items()}
    replay_scenarios = _scenario_summary(results, set(cohort))
    if record and replay_scenarios.get("trend", {}).get("risk_limit_breached", False):
        raise ValueError("the 30% drawdown limit blocked the trend candidate")
    observed_sessions = [day for day in cohort if day <= through]
    prior_digest = None
    first_missing_entry = None
    reviews = []
    bars_by_day = {bar.trade_date: bar for bar in prepared}
    for signal in signals:
        review = signal.signal_date
        opening = entry_by_review[review]
        snapshot = _snapshot(bars, actions, sessions, review)
        bar_evidence = {
            d.isoformat(): asdict(proof) for d, proof in bar_publication.items() if d <= review
        }
        action_evidence = {
            d.isoformat(): asdict(proof) for d, proof in action_publication.items() if d <= review
        }
        plan = {
            "protocol": PROTOCOL, "implementation_sha256": implementation,
            "baseline_sha256": BASELINE_SHA, "review_inputs_sha256": snapshot["sha256"],
            "publication_evidence_sha256": _digest(_json([bar_evidence, action_evidence])),
            "prior_receipt_sha256": prior_digest, "review_date": review, "first_open": opening,
            "orders": {
                name: {
                    "target_weight": controls[name][review].target_weight,
                    **_opening_plan(result, engine, controls[name][review], opening,
                                    bars_by_day[review]),
                }
                for name, result in results.items()
            },
        }
        path = receipt_dir / f"{review.isoformat()}.json"
        available_at = max([
            session_settle_at(review),
            *(proof.published_at for d, proof in bar_publication.items() if d <= review),
            *(proof.published_at for d, proof in action_publication.items() if d <= review),
        ])
        digest = _read_receipt(path, plan, available_at, opening, now)
        if record and signal == signals[-1]:
            if first_missing_entry is not None:
                raise ValueError("an earlier decision was not recorded in time")
            if available_at >= _deadline(opening):
                raise ValueError("decision evidence was published after the auction deadline")
            digest = _record_receipt(path, plan, available_at, opening)
        if digest is None and first_missing_entry is None:
            first_missing_entry = opening
        reviews.append({"plan": plan, "receipt_sha256": digest})
        prior_digest = digest

    precommitted_sessions = [
        session for session in observed_sessions
        if first_missing_entry is None or session < first_missing_entry
    ]
    scenarios = _scenario_summary(results, set(precommitted_sessions))
    risk_breached = scenarios.get("trend", {}).get("risk_limit_breached", False)
    status = "awaiting_open" if not observed_sessions else "shadow_observation"
    if len(precommitted_sessions) < len(observed_sessions):
        status = "retrospective_replay_missing_receipt"
    if risk_breached:
        status = "risk_limit_breached"
    return {
        **report, "status": status,
        "trusted_closes_through": sessions[-1], "reviews": reviews,
        "completed_shadow_sessions": len(observed_sessions),
        "precommitted_shadow_sessions": len(precommitted_sessions),
        "checkpoint_results": {
            n: {
                "complete": len(precommitted_sessions) >= n,
                "precommitted_shadow_sessions": min(len(precommitted_sessions), n),
                "scenarios": _scenario_summary(results, set(precommitted_sessions[:n])),
            }
            for n in CHECKPOINTS
        },
        "first_missing_receipt_open": first_missing_entry, "scenarios": scenarios,
        "retrospective_replay_scenarios": replay_scenarios if (
            len(precommitted_sessions) < len(observed_sessions)
        ) else {},
    }


def _scenario_summary(results: dict[str, BacktestResult], cohort: set[date]) -> dict:
    summaries = {}
    analyzer = BacktestPerformanceAnalyzer()
    for name, result in results.items():
        points = [point for point in result.equity_curve if point.trade_date in cohort]
        if not points:
            continue
        last = points[-1]
        trades = [trade for trade in result.trades if trade.trade_date <= last.trade_date]
        events = [
            event for event in result.execution_events if event.trade_date <= last.trade_date
        ]
        stats = analyzer.analyze_equity(
            initial_cash=INITIAL_CASH, equities=[point.total_equity for point in points],
        )
        summaries[name] = {
            "final_equity": last.total_equity, "return": stats.total_return,
            "maximum_drawdown": stats.maximum_drawdown, "simulated_trades": len(trades),
            "risk_limit_breached": stats.maximum_drawdown <= -RISK_LIMIT,
            "blocked_or_retry_events": len(events),
            "sell_unresolved_at_cutoff": sum(
                event.side == "sell" and event.status in ("blocked_final", "retry_scheduled")
                and event.trade_date == last.trade_date for event in events
            ),
        }
    return summaries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-decision", action="store_true")
    args = parser.parse_args()
    try:
        with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
            connection.begin()
            report = observe(connection, now=datetime.now(SHANGHAI), record=args.record_decision)
    except (ValueError, OSError, duckdb.Error) as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}))
        raise SystemExit(2) from None
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
