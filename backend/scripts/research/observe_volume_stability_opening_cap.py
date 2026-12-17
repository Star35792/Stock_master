"""Capture the pre-open CV20 ranking for the registered 10% versus 2% comparison."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.engine import ResearchOpeningOrderPolicy
from app.market.stock_board import stock_board
from scripts.research.challenge_volume_stability import (
    INITIAL_CASH,
    MAIN_BOARDS,
    OPENING_BUY_CAP_MULTIPLIER,
    PICKS,
    REBALANCE_SESSIONS,
    TARGET_WEIGHT,
    VOLUME_LOOKBACK_SESSIONS,
    ProtectedOpeningBuyEngine,
    score_snapshot,
)
from scripts.research.observe_etf_trend import (
    MAX_RECEIPT_BYTES,
    _deadline,
    _json,
    _read_receipt,
    _record_receipt,
)
from scripts.research.observe_stock_signal_lookback_pair import _open_read

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIRST_SIGNAL = date(2026, 12, 11)
FIRST_OPEN = date(2026, 12, 14)
SLOT_COUNT = 6
PROTOCOL = "cv20_opening_cap_signal_v1"
STUDY_DIR = "cv20_opening_cap_20261210"
BASELINE_MULTIPLIER = Decimal("1.10")
PRICE_TICK = Decimal("0.01")
PRIMARY_SLIPPAGE_BPS = Decimal(15)
PRIMARY_DIVIDEND_TAX = Decimal("0.20")

_SOURCE_SQL = """
SELECT m.symbol, m.trade_date, m.id, m.source_name, m.close, m.volume, m.amount,
       m.special_treatment_status, m.created_at, m.updated_at, r.id, r.row_hash, r.imported_at,
       b.id, b.batch_no, b.started_at, b.finished_at, b.status, r.special_treatment_status
FROM market.daily_bar m
LEFT JOIN raw.daily_bar r ON r.id = m.selected_raw_id AND r.symbol = m.symbol
  AND r.trade_date = m.trade_date AND r.source_name = m.source_name
  AND r.security_type = m.security_type AND r.adjust_type = m.adjust_type
  AND r.is_suspended IS DISTINCT FROM TRUE
  AND (r.open, r.high, r.low, r.close, r.volume, r.amount) IS NOT DISTINCT FROM
      (m.open, m.high, m.low, m.close, m.volume, m.amount)
LEFT JOIN raw.import_batch b ON b.id = r.batch_id AND b.source_name = r.source_name
WHERE m.trade_date BETWEEN ? AND ?
  AND m.trade_date IN (SELECT unnest(?::DATE[]))
  AND m.symbol IN (SELECT unnest(?::VARCHAR[]))
  AND m.security_type = 'stock' AND m.adjust_type = 'none'
  AND m.quality_status = 'trusted' AND NOT coalesce(m.is_suspect, false)
  AND m.is_suspended = false AND m.volume > 0 AND m.amount > 0 AND m.close > 0
ORDER BY m.symbol, m.trade_date, m.id
"""


@dataclass(frozen=True)
class Slot:
    number: int
    signal: date | None
    opening: date | None


def slots(db: duckdb.DuckDBPyConnection) -> tuple[Slot, ...]:
    rows = db.execute("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND is_open AND trade_date >= ?
        QUALIFY row_number() OVER (PARTITION BY exchange ORDER BY trade_date) <= ?
        ORDER BY trade_date
    """, [FIRST_SIGNAL, (SLOT_COUNT - 1) * REBALANCE_SESSIONS + 2]).fetchall()
    sh = tuple(day for exchange, day in rows if exchange == "SH")
    sz = tuple(day for exchange, day in rows if exchange == "SZ")
    common = min(len(sh), len(sz))
    shared = sh[:common]
    if (shared != sz[:common] or len(set(sh)) != len(sh) or len(set(sz)) != len(sz)
            or shared[:2] != (FIRST_SIGNAL, FIRST_OPEN)[:common]):
        raise ValueError("published calendars conflict with the registered CV20 schedule")
    return tuple(
        Slot(number, shared[offset] if offset < common else None,
             shared[offset + 1] if offset + 1 < common else None)
        for number, offset in enumerate(range(0, SLOT_COUNT * REBALANCE_SESSIONS,
                                               REBALANCE_SESSIONS), start=1)
    )


def _input_sessions(db: duckdb.DuckDBPyConnection, signal: date) -> tuple[date, ...]:
    rows = db.execute("""
        SELECT exchange, trade_date FROM market.trading_calendar
        WHERE exchange IN ('SH','SZ') AND is_open AND trade_date <= ?
        QUALIFY row_number() OVER (PARTITION BY exchange ORDER BY trade_date DESC) <= ?
        ORDER BY trade_date
    """, [signal, VOLUME_LOOKBACK_SESSIONS]).fetchall()
    sh = tuple(day for exchange, day in rows if exchange == "SH")
    sz = tuple(day for exchange, day in rows if exchange == "SZ")
    if (sh != sz or len(set(sh)) != VOLUME_LOOKBACK_SESSIONS or sh[-1] != signal
            or len(sh) != VOLUME_LOOKBACK_SESSIONS):
        raise ValueError("CV20 input calendar lacks 20 shared and unique sessions")
    return sh


def _close_time(day: date) -> datetime:
    return datetime.combine(day, time(15, 30), SHANGHAI)


def _verify_clock(slot: Slot, start: datetime, end: datetime) -> None:
    if slot.signal is None or slot.opening is None:
        raise ValueError("the planned slot has no published signal and opening")
    if (start.utcoffset() is None or end.utcoffset() is None
            or not _close_time(slot.signal) < start <= end < _deadline(slot.opening)):
        raise ValueError("reading is outside the registered after-close and pre-auction window")


def _implementation() -> str:
    root = Path(__file__).resolve().parents[2]
    paths = (
        "scripts/research/challenge_volume_stability.py",
        "scripts/research/observe_volume_stability_opening_cap.py",
        "scripts/research/observe_etf_trend.py",
        "scripts/research/observe_stock_signal_lookback_pair.py",
        "app/backtest/engine.py", "app/backtest/fees.py", "app/backtest/performance.py",
        "app/market/stock_board.py",
    )
    hashes = {path: sha256((root / path).read_bytes()).hexdigest() for path in paths}
    return sha256(_json(hashes)).hexdigest()


def _ceiling(close: Decimal, multiplier: Decimal) -> str:
    return str((close * multiplier).quantize(PRICE_TICK, rounding=ROUND_DOWN))


def _pool_evidence(
    db: duckdb.DuckDBPyConnection, days: tuple[date, ...], scores: list[tuple[str, Decimal]],
    start: datetime, *, require_raw_signal_status: bool = True,
) -> tuple[str, str, dict[str, list[int]], dict[str, Decimal]]:
    member_symbols = [symbol for symbol, _ in scores]
    top = dict(scores[:PICKS])
    raw_ids: dict[str, list[int]] = defaultdict(list)
    batch_by_id = {}
    closes = {}
    seen = set()
    invalid = set()
    digest = sha256(_json(scores) + b"\n")
    cursor = db.execute(_SOURCE_SQL, [days[0], days[-1], list(days), member_symbols])
    while rows := cursor.fetchmany(1_024):
        for row in rows:
            (symbol, day, _, source, close, _, _, st, created, published, raw_id, _,
             imported, batch_id, batch_no, began, finished, status, raw_st) = row
            key = symbol, day
            complete = (
                raw_id is not None and batch_id is not None and batch_no
                and all(x is not None for x in (created, published, imported, began, finished))
                and created <= published < start
                and _close_time(day) <= imported <= published
                and began <= imported <= finished < start
                and status in {"success", "partial_success"}
                and (not require_raw_signal_status or day != days[-1] or st == raw_st == "normal")
            )
            if key in seen or not complete:
                invalid.add(key)
                continue
            seen.add(key)
            digest.update(_json(row) + b"\n")
            batch_by_id[batch_id] = source, batch_no, began, finished, status
            if symbol in top:
                raw_ids[symbol].append(raw_id)
                if day == days[-1]:
                    closes[symbol] = close
    missing = len(member_symbols) * len(days) - len(seen)
    if missing or invalid:
        raise ValueError(f"original CV20 pool lacks auditable inputs: {missing} missing, "
                         f"{len(invalid)} invalid or duplicate keys")
    batches = sha256(_json(sorted(batch_by_id.items()))).hexdigest()
    return digest.hexdigest(), batches, dict(raw_ids), closes


def _initial_frozen_orders(slot: Slot, closes: dict[str, Decimal]) -> dict[str, dict]:
    assert slot.signal is not None and slot.opening is not None
    symbols = sorted(closes)
    bars = [SimpleNamespace(symbol=symbol, trade_date=slot.signal, open=closes[symbol],
                            close=closes[symbol], security_type="stock", adjust_type="none")
            for symbol in symbols]
    signals = [TargetWeightSignal(slot.signal, symbol, TARGET_WEIGHT) for symbol in symbols]
    calendar = {symbol: [slot.signal, slot.opening] for symbol in symbols}
    fees = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=PRIMARY_SLIPPAGE_BPS)
    plans = {}
    for name, engine_class in (("baseline", DailyEventBacktestEngine),
                               ("protected", ProtectedOpeningBuyEngine)):
        engine = engine_class(initial_cash=INITIAL_CASH, fee_model=fees)
        result = engine.run(
            bars=bars, signals=signals, execution_calendar=calendar,
            research_opening_orders=ResearchOpeningOrderPolicy(require_price_limits=True),
            research_observed_through=slot.signal, assumed_dividend_tax_rate=PRIMARY_DIVIDEND_TAX,
        )
        orders = result.frozen_opening_orders
        plans[name] = {
            "order_sha256": sha256(_json([asdict(row) for row in orders])).hexdigest(),
            "buys": [[row.symbol, row.quantity_delta, row.buy_price_ceiling, row.reserved_cash]
                     for row in orders],
        }
    return plans


def _capture_plan(
    db: duckdb.DuckDBPyConnection, slot: Slot, start: datetime,
) -> dict[str, Any]:
    _verify_clock(slot, start, start)
    assert slot.signal is not None and slot.opening is not None
    days = _input_sessions(db, slot.signal)
    scores = score_snapshot(db, slot.signal)
    if len(scores) < PICKS:
        raise ValueError(f"original CV20 scorer returned only {len(scores)} eligible stocks")
    data_sha, batch_sha, raw_ids, closes = _pool_evidence(db, days, scores, start)
    plan = {
        "protocol": PROTOCOL, "slot": slot.number, "signal": slot.signal.isoformat(),
        "opening": slot.opening.isoformat(), "read_started_at": start.isoformat(),
        "input_days": [day.isoformat() for day in days],
        "eligible_stock_count": len(scores), "input_sha256": data_sha,
        "raw_batch_sha256": batch_sha, "implementation_sha256": _implementation(),
        "primary_fee_model": "a_share_cost_v2", "primary_slippage_bps": str(PRIMARY_SLIPPAGE_BPS),
        "primary_dividend_tax_reserve": str(PRIMARY_DIVIDEND_TAX),
        "candidates": [
            {"symbol": symbol, "cv20": str(score), "weight": str(TARGET_WEIGHT),
             "signal_close": str(closes[symbol]),
             "baseline_buy_ceiling": _ceiling(closes[symbol], BASELINE_MULTIPLIER),
             "protected_buy_ceiling": _ceiling(closes[symbol], OPENING_BUY_CAP_MULTIPLIER),
             "selected_raw_ids": raw_ids[symbol]}
            for symbol, score in scores[:PICKS]
        ],
    }
    if slot.number == 1:
        plan["initial_cash"] = str(INITIAL_CASH)
        plan["initial_frozen_orders"] = _initial_frozen_orders(slot, closes)
    return plan


def _receipt_path(directory: Path, slot: Slot) -> Path:
    return directory / f"signal-{slot.number:02}.json"


def _study_directory(database: Path) -> Path:
    identity = sha256(database.name.encode()).hexdigest()[:16]
    return database.parent / "research_observations" / f"{STUDY_DIR}_{identity}"


def _validate_plan(plan: dict[str, Any], slot: Slot) -> tuple[datetime, datetime]:
    if slot.signal is None or slot.opening is None:
        raise ValueError("receipt has no published slot")
    if ((plan["protocol"], plan["slot"], plan["signal"], plan["opening"])
            != (PROTOCOL, slot.number, slot.signal.isoformat(), slot.opening.isoformat())):
        raise ValueError("receipt conflicts with the registered slot")
    start = datetime.fromisoformat(plan["read_started_at"])
    end = datetime.fromisoformat(plan["read_completed_at"])
    _verify_clock(slot, start, end)
    days = [date.fromisoformat(day) for day in plan["input_days"]]
    if (days != sorted(set(days)) or len(days) != VOLUME_LOOKBACK_SESSIONS
            or days[-1] != slot.signal or type(plan["eligible_stock_count"]) is not int
            or plan["eligible_stock_count"] < PICKS):
        raise ValueError("invalid CV20 input calendar or eligible stock count")
    for name in ("input_sha256", "raw_batch_sha256", "implementation_sha256"):
        if len(plan[name]) != 64 or len(bytes.fromhex(plan[name])) != 32:
            raise ValueError("invalid CV20 evidence digest")
    candidates = plan["candidates"]
    ranks = []
    seen_raw = set()
    for row in candidates:
        symbol = row["symbol"]
        cv = Decimal(row["cv20"])
        close = Decimal(row["signal_close"])
        identifiers = row["selected_raw_ids"]
        if (stock_board(symbol) not in MAIN_BOARDS or not cv.is_finite() or cv < 0
                or not close.is_finite() or close <= 0 or row["weight"] != str(TARGET_WEIGHT)
                or row["baseline_buy_ceiling"] != _ceiling(close, BASELINE_MULTIPLIER)
                or row["protected_buy_ceiling"] != _ceiling(close, OPENING_BUY_CAP_MULTIPLIER)
                or len(identifiers) != VOLUME_LOOKBACK_SESSIONS
                or any(type(key) is not int or key <= 0 for key in identifiers)
                or len(set(identifiers)) != VOLUME_LOOKBACK_SESSIONS
                or seen_raw.intersection(identifiers)):
            raise ValueError("invalid frozen candidate or raw identifiers")
        seen_raw.update(identifiers)
        ranks.append((cv, symbol))
    if (len(ranks) != PICKS or len({symbol for _, symbol in ranks}) != PICKS
            or ranks != sorted(ranks)):
        raise ValueError("invalid frozen CV20 ranking")
    primary = ("a_share_cost_v2", str(PRIMARY_SLIPPAGE_BPS), str(PRIMARY_DIVIDEND_TAX))
    if (plan["primary_fee_model"], plan["primary_slippage_bps"],
            plan["primary_dividend_tax_reserve"]) != primary:
        raise ValueError("invalid primary fee scenario")
    if slot.number == 1:
        closes = {row["symbol"]: Decimal(row["signal_close"]) for row in candidates}
        expected_orders = _initial_frozen_orders(slot, closes)
        if (plan["initial_cash"] != str(INITIAL_CASH)
                or _json(plan["initial_frozen_orders"]) != _json(expected_orders)):
            raise ValueError("initial order evidence conflicts with the advertised signal")
    elif "initial_frozen_orders" in plan or "initial_cash" in plan:
        raise ValueError("later signals require independent carried account evidence")
    return start, end


def _existing_receipt(directory: Path, slot: Slot, now: datetime) -> str | None:
    path = _receipt_path(directory, slot)
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_RECEIPT_BYTES + 1)
    except FileNotFoundError:
        return None
    try:
        if len(raw) > MAX_RECEIPT_BYTES:
            raise ValueError("receipt has no comparable slot or exceeds the size cap")
        plan = json.loads(raw)["plan"]
        _, end = _validate_plan(plan, slot)
        assert slot.opening is not None
        return _read_receipt(path, plan, end, slot.opening, now)
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise ValueError(f"invalid CV20 receipt {path.name}: {error}") from error


def capture(database: Path, directory: Path, opening: date) -> str:
    start = datetime.now(UTC)
    with _open_read(database) as db:
        slot = next((item for item in slots(db) if item.opening == opening), None)
        if slot is None:
            raise ValueError("requested opening is not a published CV20 slot")
        existing = _existing_receipt(directory, slot, start)
        if existing is not None:
            return existing
        plan = _capture_plan(db, slot, start)
    end = datetime.now(UTC)
    plan["read_completed_at"] = end.isoformat()
    _validate_plan(plan, slot)
    try:
        return _record_receipt(_receipt_path(directory, slot), plan, end, opening)
    except ValueError:
        existing = _existing_receipt(directory, slot, datetime.now(UTC))
        if existing is None:
            raise
        return existing


def status(database: Path, directory: Path, now: datetime) -> dict[str, Any]:
    with _open_read(database) as db:
        planned = slots(db)
        latest, = db.execute("""
            SELECT max(trade_date) FROM market.daily_bar
            WHERE security_type = 'stock' AND adjust_type = 'none' AND quality_status = 'trusted'
              AND NOT coalesce(is_suspect, false)
        """).fetchone()
    rows = []
    for slot in planned:
        row = {"slot": slot.number, "signal": slot.signal, "opening": slot.opening}
        try:
            receipt = _existing_receipt(directory, slot, now)
        except ValueError as error:
            rows.append({**row, "status": "invalid_signal_receipt", "reason": str(error),
                         "signal_receipt_sha256": None})
            continue
        if receipt is not None:
            state = "signal_recorded"
        elif slot.signal is None or slot.opening is None:
            state = "awaiting_calendar"
        elif now <= _close_time(slot.signal):
            state = "awaiting_signal_close"
        elif now < _deadline(slot.opening):
            state = "preopen_capture_pending"
        else:
            state = "missed_preopen_capture"
        rows.append({**row, "status": state, "signal_receipt_sha256": receipt})
    return {
        "protocol": PROTOCOL, "as_of": now.astimezone(SHANGHAI),
        "latest_trusted_stock_day": latest, "slots": rows,
        "planned_slots": SLOT_COUNT,
        "recorded_signals": sum(row["status"] == "signal_recorded" for row in rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/stock_master.duckdb"))
    parser.add_argument("--record-signal", type=date.fromisoformat, metavar="OPENING_DATE")
    args = parser.parse_args()
    database = args.database.resolve()
    directory = _study_directory(database)
    try:
        receipt = capture(database, directory, args.record_signal) if args.record_signal else None
        report = status(database, directory, datetime.now(UTC))
    except (ValueError, duckdb.Error) as error:
        parser.error(str(error))
    if receipt is not None:
        report["recorded_signal_sha256"] = receipt
    print(json.dumps(report, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
