"""Mask stored price bands after replay. No raw data or masked prices enter the account."""

import json
from collections import Counter, defaultdict
from copy import copy
from decimal import ROUND_HALF_UP, Decimal

import duckdb

from app.market.price_limit import limit_band_for_symbol
from app.market.stock_board import stock_board
from scripts.research import (
    compare_stock_risk_filters as trial,
    replay_dynamic_stock_pool as replay,
)


def _masked_policy(inputs, sessions):
    stored = inputs.audit
    if stored is None or stored.adjacent_keys or stored.provisional_keys:
        raise ValueError("masking requires the original status audit")
    # The engine enriches bars in place after recording the original paired limits.
    # Its bar.limit_* values cannot serve as the reference for this check.
    hidden = copy(stored)
    hidden.bands = stored.bands.copy()
    quotes = dict(inputs.quotes)
    keys = []
    for key, (kind, _, _) in sorted(stored.bands.items()):
        if kind != "stored_unverified":
            continue
        keys.append(key)
        bar = quotes[key] = copy(quotes[key])
        bar.pre_close = bar.limit_up = bar.limit_down = None
        hidden.bands[key] = ("missing_reference", None, None)
    return keys, hidden.with_adjacent_closes(quotes, inputs.events, sessions)


def _symmetric(bar, close, status):
    """Diagnostic fingerprint of a rounded step around the *unadjusted* prior close."""
    if status != "normal":
        return None
    band = limit_band_for_symbol(
        bar.symbol, security_type="stock", trade_date=bar.trade_date,
        special_treatment_status="normal",
    )
    if band is None:
        return None
    step = (close * band).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return close + step, close - step


def masking_report(inputs, sessions, trades):
    """Score every stored pair, including missing predictions, on the full exchange grid."""
    stored = inputs.audit
    keys, masked = _masked_policy(inputs, sessions)
    fills = {(t.symbol, t.trade_date): t for t in trades}
    if len(fills) != len(trades) or not fills.keys() <= stored.bands.keys():
        raise ValueError("duplicate or unbound fill")
    groups = defaultdict(Counter)
    previous = dict(zip(sessions[1:], sessions, strict=False))
    discrepancies = Counter()
    differences = []
    rows = []
    for key in keys:
        symbol, day = key
        bar = inputs.quotes[key]
        board = stock_board(symbol)
        truth = stored.bands[key][1:]
        kind, up, down = masked.bands[key]
        if up is None or down is None:
            outcome = "unavailable"
        else:
            outcome = "matched" if truth == (up, down) else "different"
        before, after = stored.check(bar), masked.check(bar)
        trade = fills.get(key)
        event = "ex_date" if symbol in inputs.events.get(day, {}) else "ordinary"
        if outcome == "different":
            prior = inputs.quotes[symbol, previous[day]].close
            fingerprint = _symmetric(bar, prior, stored.status[key])
            cause = "symmetric_unadjusted" if truth == fingerprint else "other"
            discrepancies[f"{event}:{cause}"] += 1
            if truth[0] == up and truth[1] + Decimal("0.01") == down:
                discrepancies[f"{event}:lower_one_cent_below"] += 1
        for label in (
            "all", f"source:{bar.source_name}", f"month:{day:%Y-%m}",
            f"board:{board.name if board else 'unknown'}",
            event,
            "filled" if trade else "unfilled",
        ):
            count = groups[label]
            count[outcome] += 1
            if before.can_buy != after.can_buy:
                count["buy_changed"] += 1
            if before.can_sell != after.can_sell:
                count["sell_changed"] += 1
            if trade:
                allowed = after.can_buy if trade.side == "buy" else after.can_sell
                if not allowed or not down <= trade.fill_price <= up:
                    count["fill_rejected"] += 1
        row = (symbol, day, truth, kind, up, down, before, after, trade.side if trade else None)
        rows.append(row)
        if outcome != "matched" and len(differences) < 10:
            differences.append(row)
    return dict(
        stored_pairs=len(keys), groups=dict(groups), masked_sha256=replay.digest(rows),
        first_exceptions=differences, difference_features=dict(discrepancies),
    )


def recent():
    """Replay first and close both database handles before any post-hoc comparisons."""
    period = trial.PERIODS["recent"]
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, trial.RELEASE)
    with duckdb.connect(config={
        "threads": 4, "memory_limit": "5GB", "max_temp_directory_size": "0B",
    }) as con:
        control, config, candidates, days, policy, evidence, _ = trial.prepare_panel(
            con, store, period, selection_policy="training_ic_v2",
        )
        _, decisions, paths = trial.make_paths(
            con, days, config, candidates, evidence, policy, "reduced30",
        )
        signals = paths["plain"].signals
        sessions = days[trial.TRAIN:]
        inputs = replay.market_inputs(
            con, signals, sessions, exclude_suspended=True, defer_action_checks=True,
            audit_slippage_bps=Decimal(config["slippage_bps"]),
        )
        stored = inputs.audit
        adjacent = stored.with_adjacent_closes(inputs.quotes, inputs.events, sessions)
        reports = {}
        for label, audit in (("stored", stored), ("adjacent", adjacent)):
            result = replay.replay(
                con, config, signals, inputs, use_plan_quantities=True, tradability_policy=audit,
            )
            reports[label] = dict(
                trades=len(result.trades), final_equity=result.final_equity,
                trades_sha256=replay.digest(result.trades),
                equity_sha256=replay.digest(replay.combined([result]).total_equity),
                audit=audit.report(inputs.quotes, None, result),
            )
            if label == "adjacent":
                trades = result.trades
        if replay.control_digest(con, period.history, period.end) != control:
            raise ValueError("control inputs changed during replay")
    if replay.verified_files(store, trial.RELEASE) != files:
        raise ValueError("warm inputs changed during replay")
    report = dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, release=trial.RELEASE, market_sha256=replay.digest(files),
        control_sha256=control, sessions_sha256=replay.digest(days),
        evidence_sha256=replay.digest({k: list(v.items()) for k, v in evidence.items()}),
        gate_fallback="reduced30", test_days=len(sessions), training_days=trial.TRAIN,
        config={k: config[k] for k in (
            "top_n", "rebalance_interval", "initial_cash", "signal_lag", "lot_size",
            "portfolio_constraints", "fee_model_version", *trial.FEE_RATES,
        )},
        policy=policy.to_snapshot(), gates=[w["gate"] for w in decisions],
        signals_sha256=replay.digest(signals), accounts=reports,
    )
    return report, inputs, sessions, adjacent, trades


def run():
    report, inputs, sessions, _, trades = recent()
    report["masking"] = masking_report(inputs, sessions, trades)
    return report


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False))
