"""Cover all joint phase shifts under separate settlement assumptions. Research only."""

import argparse
import json
from copy import copy, deepcopy
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

import duckdb

from app.backtest.stock_scenario import StockExecutionStress, UnsettledStockAction
from scripts.research import (
    challenge_stock_rejection_phases as phases,
    compare_stock_factor_portfolios as portfolios,
    compare_stock_rejection_factors as study,
    compare_stock_risk_filters as ref,
    replay_dynamic_stock_pool as replay,
)
from scripts.research.stock_status_audit import StatusAudit
from scripts.research.stock_suspension_ledger import Ledger, sources

SCENARIOS = ("adjacent", "stress")
MODES = ("strict", "decline_floor", "defer_floor", "defer_ceil")


def execute(con, config, signals, inputs, facts, sessions, inferred, scenario, mode):
    if mode not in MODES or scenario not in SCENARIOS:
        raise ValueError("unknown settlement mode")
    terms, tax = portfolios.cost_terms(config, scenario)
    policy = copy(inferred)
    policy.evidence = deepcopy(policy.evidence)
    policy.slippage = Decimal(terms["slippage_bps"]) / 10000
    stress = None if mode == "strict" else StockExecutionStress(
        fractional="ceil" if mode == "defer_ceil" else "floor", decline_rights=True,
    )
    if (
        not isinstance(policy, StatusAudit) or not isinstance(inputs.audit, StatusAudit)
        or policy.provisional_keys or policy.slippage != Decimal(terms["slippage_bps"]) / 10000
        or (stress is not None and stress.adjustments)
        or not inputs.events.keys() <= set(sessions)
    ):
        raise ValueError("settlement requires a fresh audited plan-quantity replay")
    # A day with no events still receives a callback to check today's pending securities.
    ledger = Ledger(
        events={d: inputs.events.get(d, {}) for d in sessions}, industries=inputs.industries,
        tax_rate=tax, stress=stress, use_plan_quantities=True, inputs=inputs, facts=facts,
        days=sessions, defer=mode in ("defer_floor", "defer_ceil"),
    )
    row = dict(
        adjustments=stress.adjustments if stress else [], released=ledger.completed,
        source_sha256=facts.sha256,
    )
    try:
        result = replay.engine(terms, tradability_policy=policy).run(
            bars=[*inputs.quotes.values(), *inputs.marks.values()],
            signals=signals, execution_calendar=inputs.calendar, stock_scenario=ledger,
        )
        for events in (inputs.events, ledger.applied):
            replay.verify_execution(con, result, inputs.marks, events, inputs.suspended_days)
        ledger.verify(result)
    except (UnsettledStockAction, replay.UnresolvedStockMark) as exc:
        row.update(
            blocked=str(exc), pending=list(ledger.pending.values()),
            audit_sha256=replay.digest(policy.evidence),
        )
        return row, ledger.openings
    row.update(
        audit_sha256=replay.digest(policy.report(inputs.quotes, None, result)),
        declined_orders=sum(
            e.reason == "research:declined_rights_ex_date" for e in result.execution_events
        ),
        trades=len(result.trades), execution_events_sha256=replay.digest(result.execution_events),
    )
    if not result.trades:
        return dict(row, blocked="no fills"), ledger.openings
    curve = replay.combined([result])
    return dict(
        row, total=curve.total_return, drawdown=curve.maximum_drawdown,
        two_sided_turnover=curve.turnover_rate, equity_sha256=replay.digest(curve.total_equity),
        trades_sha256=replay.digest(result.trades),
    ), ledger.openings


def verify_anchor(row, original):
    for field in (
        "blocked", "trades", "total", "drawdown", "two_sided_turnover", "audit_sha256",
        "equity_sha256", "trades_sha256", "execution_events_sha256",
    ):
        if json.loads(json.dumps(row.get(field), default=str)) != original.get(field):
            raise ValueError(f"phase archive drift in {field}")


def run_modes(con, config, path, sessions, original):
    inputs = replay.market_inputs(
        con, path.signals, sessions, exclude_suspended=True, defer_action_checks=True,
        audit_slippage_bps=Decimal(config["slippage_bps"]),
    )
    inferred = inputs.audit.with_adjacent_closes(inputs.quotes, inputs.events, sessions)
    facts = sources(con, inputs, sessions)
    result = {}
    for scenario in SCENARIOS:
        rows = result[scenario] = {}
        anchor = []
        for mode in MODES:
            row, openings = execute(
                con, config, path.signals, inputs, facts, sessions, inferred, scenario, mode,
            )
            if mode == "strict":
                verify_anchor(row, original[scenario])
                anchor = openings
            common = next(
                (i for i, (x, y) in enumerate(zip(anchor, openings, strict=False)) if x != y),
                min(len(anchor), len(openings)),
            )
            for key in ("released", "pending"):
                if key in row:
                    row[key] = [dict(item, terms=asdict(item["terms"])) for item in row[key]]
            rows[mode] = dict(
                row, matching_openings=common, prefix_sha256=replay.digest(openings[:common]),
            )
            if mode != "strict" and "blocked" not in rows["strict"]:
                row_unchanged = all(
                    row.get(k) == rows["strict"].get(k)
                    for k in ("equity_sha256", "trades_sha256", "execution_events_sha256")
                )
                rows[mode]["unchanged"] = row_unchanged
                if not row_unchanged and not (
                    row["adjustments"] or row["released"] or row.get("declined_orders")
                ):
                    raise ValueError("account changed without a settlement intervention")
    if facts.sha256 != sources(con, inputs, sessions).sha256:
        raise ValueError("suspension evidence changed")
    return result


def compare(con, store, label, original):
    period = ref.PERIODS[label]
    control, config, candidates, days, policy, evidence, _ = ref.prepare_panel(
        con, store, period, selection_policy="training_ic_v2", all_refits=True,
        include_label_bars=True,
    )
    execution = {k: config[k] for k in (
        "initial_cash", "top_n", "rebalance_interval", "signal_lag", "lot_size",
        "portfolio_constraints", "fee_model_version", *ref.FEE_RATES,
    )}
    if (
        original["control_sha256"] != control or original["sessions_sha256"] != replay.digest(days)
        or original["execution"] != json.loads(json.dumps(execution, default=str))
        or original["policy"] != json.loads(json.dumps(policy.to_snapshot(), default=str))
        or original["evidence_sha256"] != replay.digest({
            k: list(v.items()) for k, v in evidence.items()
        })
        or [r["offset"] for r in original["phases"]] != list(range(21))
    ):
        raise ValueError("wrong phase input")
    rows = []
    for offset, old in enumerate(original["phases"][:20]):
        paths, _, decisions = phases.build_paths(
            con, days, config, candidates, evidence, policy, offset,
        )
        if (
            old["decisions_sha256"] != replay.digest(decisions)
            or old["targets_sha256"] != {k: replay.digest(p.signals) for k, p in paths.items()}
        ):
            raise ValueError("original model or targets changed")
        accounts = {
            k: run_modes(con, config, path, days[ref.TRAIN:], old["accounts"][k])
            for k, path in paths.items()
        }
        rows.append(dict(offset=offset, targets_sha256=old["targets_sha256"], accounts=accounts))
    if control != replay.control_digest(con, period.history, period.end):
        raise ValueError("control inputs changed")
    return dict(
        test=[period.start, period.end], control_sha256=control, execution=execution,
        phases=rows,
    )


def run(archive, periods=study.PERIODS):
    store = replay.WarmLayerStore()
    files = replay.verified_files(store, ref.RELEASE)
    if (
        archive["market_sha256"] != replay.digest(files) or archive["release"] != ref.RELEASE
        or set(archive["periods"]) != set(study.PERIODS)
    ):
        raise ValueError("wrong phase archive")
    reports = {}
    for label in periods:
        with duckdb.connect(config={
            "threads": 3, "memory_limit": "4GB", "max_temp_directory_size": "0B",
        }) as con:
            reports[label] = compare(con, store, label, archive["periods"][label])
    if files != replay.verified_files(store, ref.RELEASE):
        raise ValueError("warm inputs changed")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, seed_contract_run=94, release=ref.RELEASE,
        market_sha256=replay.digest(files), band_rule_version=ref.BAND_RULE_VERSION,
        status_policy=ref.STATUS_POLICY, factor_version=ref.VERSION,
        phase_digest=replay.digest(archive), execution_modes=MODES, periods=reports,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=Path, required=True)
    parser.add_argument("--period", choices=study.PERIODS)
    args = parser.parse_args()
    result = run(
        json.loads(args.phases.read_text(encoding="utf-8")),
        [args.period] if args.period else study.PERIODS,
    )
    print(json.dumps(
        result, default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
