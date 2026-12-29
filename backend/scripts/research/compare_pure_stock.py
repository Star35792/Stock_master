"""Read-only diagnostics for already authenticated pure-stock replays.

The caller passes normalized JSON from the original replay or the verified
non-subscription scenario. Amounts are CNY and rates are fractions. Account
groups describe all complete starts. Comparisons use only the pair's actual
common offsets, never the intersection across unrelated policies.
"""

import re
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date
from decimal import Context, Decimal as D, DecimalException, Inexact, localcontext
from itertools import product

from scripts.research import (
    bank_stock_policy as banks,
    compare_mixed_costs as costs,
    compare_mixed_pairs as paired,
    disclosed_stock_policy as disclosures,
    main_board_price_panel as panel,
    mixed_account_pairs as pairs,
    mixed_cash_account as account,
    mixed_cash_orders as orders,
    pure_entry_portfolio as entry,
    pure_peer_switch as peers,
    pure_stock_positions as positions,
    pure_stock_selection as selection,
    pure_stock_signals as signals,
    pure_transition_policy as transition,
    replay_mixed_accounts as replay,
    replay_mixed_policy_rights as rights,
)

VERSION = "pure_stock_summary_v1"
SOURCE = "pure_stock_income_v1"
PLAN = "20261228-1630-pure-stock-plan"
BASE = "inc_stocks"
POLICIES = (
    "old", BASE, "floor", "retain8", "floor_retain8", "cut", "volume", "jump_half",
    "uniform", "starter",
)
EXTRA_PAIRS = (
    (BASE, "old"), ("floor_retain8", "floor"), ("floor_retain8", "retain8"),
    ("jump_half", "uniform"), *signals.CONTROLS, *disclosures.CONTROLS, *banks.CONTROLS,
    *transition.CONTROLS, *entry.CONTROLS, *peers.CONTROLS,
)
EXIT_COUNTS = ("exit_signals", "exit_orders", "exit_fills")
HOLD = {"exit_hold", "exit_daily", "exit_value_hold"} | {
    k for policy in (disclosures, banks, transition, entry)
    for k, cfg in policy.contract().items() if cfg["sell"] == "hold"
}
EXTRA_METRICS = (
    "cagr", "net", "exposure", "turnover", "commission", "friction", "stock_gross",
    "tax", "pending_tax", "trades", "unfilled", *EXIT_COUNTS,
)
SCENARIOS = tuple(product(pairs.FLAGS, pairs.FLAGS))


def _disclosures(result):
    bank = result["version"] == banks.VERSION
    sample = "income" if result["version"] == transition.VERSION else "value"
    if bank:
        from scripts.research import replay_bank_stock as study
    elif result["version"] == transition.VERSION:
        from scripts.research import replay_pure_transition as study
    elif result["version"] == entry.VERSION:
        from scripts.research import replay_pure_entry as study
    else:
        from scripts.research import replay_disclosed_stock as study

    rules = result["rules"]
    check = rules["disclosures"]
    archive = rules["filing_provenance"]
    base = study.base.rules(rules["panel"], rules["legacy_checks"])
    expected = study.rules(base, check, archive)
    hashes = result["personal_checks"]
    if (
        tuple(result["names"]) != study.NAMES or result["plan"] != study.PLAN
        or set(hashes) != set(study.CONTROL)
        or not all(costs.SHA.fullmatch(hashes[k]) for k in study.CONTROL)
        or not costs.SHA.fullmatch(result["base_original_sha256"])
        or check["sessions"] != 1440
        or (check["bank_complete"] if bank else check["ordinary_complete"][sample]) < 1
        or not all(costs.SHA.fullmatch(check[k]) for k in (
            "calendar", "observations_sha256", "documents_sha256",
        ))
        or archive["research_only"] is not True or archive["pit_verified"] is not False
        or archive["automatic_promotion"] is not False or archive["ex_post"] is not True
        or any(not costs.SHA.fullmatch(archive[k]) for k in (
            "scope_sha256", "receipts_sha256", "values_sha256",
        ))
        or paired._digest(rules) != paired._digest(expected)
        or paired._digest(result["costs"]) != paired.PERSONAL_FEES
    ):
        raise ValueError("unverified disclosure inputs, groups or control paths")


def _contract(result):
    proof, names = result["rules"], result["names"]
    policy = {
        disclosures.VERSION: disclosures, banks.VERSION: banks, transition.VERSION: transition,
        entry.VERSION: entry, peers.VERSION: peers,
    }.get(result["version"])
    plan = policy.PLAN if policy else PLAN
    if policy is peers:
        from scripts.research import replay_pure_peer

        replay_pure_peer.validate(result)
    elif policy:
        _disclosures(result)
    exits = {n for n in names if re.fullmatch(r"exit_[a-z0-9_]+", n)}
    common = set(names) - exits
    config = proof.get("exits", {})
    expected = signals.contract()
    if policy:
        expected.update(policy.contract())
    if exits and (
        not exits <= expected.keys()
        or proof.get("signal_plan") != signals.PLAN
        or proof.get("signals") != signals.VERSION
        or proof.get("signal_primary") != ("exit_thesis" if "exit_thesis" in exits
                                            else proof["primary"])
        or config != {k: expected[k] for k in exits}
        or ("exit_full" in exits and proof.get("reinvestment_plan") != signals.REINVESTMENT)
    ):
        raise ValueError("different pure-stock exit policy")
    if (
        result["version"] not in (
            SOURCE, disclosures.VERSION, banks.VERSION, transition.VERSION, entry.VERSION,
            peers.VERSION,
        )
        or result["plan"] != plan
        or proof["baseline"] != BASE or proof["tariff"] != "huaxin"
        or proof["positions"] != positions.VERSION
        or proof["panel"]["version"] != selection.VERSION
        or proof.get("plan", plan) != plan or proof.get("interval", 60) != 60
        or ("legacy_body" in proof and proof["panel"].get("watch_version")
            != selection.WATCH_VERSION)
        or common not in (set(POLICIES), {"old", BASE})
        or (proof["primary"] != "floor" if "floor" in common else proof["primary"] not in exits)
        or not isinstance(config, dict) or config.keys() != exits
        or result["automatic_promotion"] is not False
        or result["fill_version"] != orders.VERSION or result["book_version"] != account.VERSION
        or paired._digest(result["data"]) != panel.INPUT_SHA
        or paired._digest(proof["panel"]) != proof["panel_sha256"]
        or result["issuer"]["sha256"] != replay.PRICE_PROOF
    ):
        raise ValueError("different pure-stock experiment, fee basis or input evidence")
    if "non_subscription" in result:
        source = result["non_subscription"]
        if (
            source["version"] != rights.VERSION
            or not all(costs.SHA.fullmatch(source[k]) for k in ("source_sha256", "rows_sha256"))
            or any(type(source[k]) is not int for k in ("completed", "affected"))
            or not 0 <= source["completed"] <= source["affected"]
        ):
            raise ValueError("invalid non-subscription provenance")


def _count(audit, name):
    value = audit.get(name, 0)
    if type(value) is not int or value < 0:
        raise ValueError("invalid audit count")
    return value


def _check_scenario(windows, source):
    # A derived path can encounter more than one verified rights issue. Count
    # completed replacement accounts, not events or supplemental assumptions.
    resumed = sum(
        _count(r, "declined") > 0
        for win in windows for r in win["accounts"] if not r["supplemental"] and "blocked" not in r
    )
    if resumed != (source["completed"] if source else 0):
        raise ValueError("strict accounts do not match the declared rights scenario")


def _values(row, days):
    if "blocked" in row:
        if any(k in row for k in (*EXTRA_METRICS, "fees", "execution_sha256", "holdings_sha256")):
            raise ValueError("partial metrics on interrupted account")
        return row["blocked"]
    values = costs._costs(row)
    number, audit = pairs._number, row["audit"]
    for k in ("exposure", "stock_gross", "tax", "pending_tax", "cagr"):
        values[k] = number(row[k])
    with localcontext(Context(prec=28)):
        annual = (number(row["final"])/account.INITIAL)**(paired.metrics.CALENDAR_YEAR/days)-1
    if (
        row["calendar_days"] != days or values["cagr"] != annual
        or not 0 <= values["exposure"] <= 1
        or values["exposure"] != number(row["stock_exposure"])
        or min(values[k] for k in ("stock_gross", "tax", "pending_tax")) < 0
        or any(number(row[k]) for k in ("fund_exposure", "fund_pnl", "fund_paid"))
        or any(_count(audit, k) for k in ("fund_trades", "fund_days", "mixed_days"))
    ):
        raise ValueError("unexpected ETF activity, annualization or distribution")
    for k in EXIT_COUNTS:
        values[k] = D(_count(audit, k))
    submitted = _count(audit, "orders")
    values["unfilled"] = D(submitted - _count(row, "pending")) - values["trades"]
    if (
        values["unfilled"] < 0 or values["exit_fills"] > values["trades"]
        or not values["exit_fills"] <= values["exit_orders"] <= submitted
        or values["exit_orders"] and not values["exit_signals"]
        or row["name"] in HOLD and any(values[k] for k in EXIT_COUNTS)
        or not row["name"].startswith("exit_") and any(values[k] for k in EXIT_COUNTS)
    ):
        raise ValueError("inconsistent signal or order counts")
    values.update(execution=row["execution_sha256"], holdings=row["holdings_sha256"])
    return values


def _index(window, names):
    pairs._grid(window["accounts"], names)
    days = (date.fromisoformat(window["end"])-date.fromisoformat(window["start"])).days
    grid = defaultdict(dict)
    for row in window["accounts"]:
        key = row["name"], row["interval"], row["supplemental"], row["stress"]
        grid[key][row["offset"]] = _values(row, days)
    return grid


def _group(rows, extra, stress):
    blocked = Counter(v for v in rows.values() if isinstance(v, str))
    valid = {i: rows[i] for i in pairs.OFFSETS if not isinstance(rows[i], str)}
    worst = min(valid, key=lambda i: valid[i]["drawdown"], default=None)
    stats = dict(
        supplemental=extra, stress=stress, complete=len(valid), blocked=blocked.total(),
        blocked_reasons=dict(sorted(blocked.items())), worst_drawdown_offset=worst,
        worst_drawdown=valid[worst]["drawdown"] if valid else None,
        sharpe_count=sum(v["sharpe"] is not None for v in valid.values()),
    )
    for key in ("total", "drawdown", "sharpe", *EXTRA_METRICS):
        stats["median_"+key] = pairs._median([v[key] for v in valid.values() if v[key] is not None])
    for key in EXIT_COUNTS:
        stats["sum_"+key] = sum(int(v[key]) for v in valid.values())
    return stats


def _extend(layer, left, right):
    offsets = layer["offsets"]
    for key in EXTRA_METRICS:
        lhs, rhs = ([side[i][key] for i in offsets] for side in (left, right))
        layer["median_"+key] = pairs._median(lhs)
        layer["baseline_median_"+key] = pairs._median(rhs)
        layer["median_"+key+"_delta"] = pairs._median([x-y for x, y in zip(lhs, rhs, strict=True)])
    for key, field in (
        ("execution", "executions"), ("holdings", "holdings"), ("trades", "trade_counts"),
    ):
        layer["changed_"+field] = sum(left[i][key] != right[i][key] for i in offsets)
    for key in EXIT_COUNTS:
        layer["sum_"+key] = sum(int(left[i][key]) for i in offsets)
        layer["baseline_sum_"+key] = sum(int(right[i][key]) for i in offsets)


def _compare(result, grids, name, baseline, interval):
    report = paired.objectives(result, name, baseline, interval, schedule="huaxin")
    for grid, window in zip(grids, [report["continuous"], *report["windows"]], strict=True):
        comparable = set(window["common_offsets"])
        for layer in window["by_settlement"]:
            comparable.intersection_update(layer["sharpe_offsets"])
            key = interval, layer["supplemental"], layer["stress"]
            _extend(layer, grid[name, *key], grid[baseline, *key])
        window["common_sharpe_offsets"] = sorted(comparable)
        window["insufficient"] = len(comparable) < pairs.REQUIRED
    return report


def summarize(result):
    """Describe both frequencies and all seven windows, without modifying the source.

    Keys are groups[name][frequency] and comparisons[name][baseline][frequency],
    with frequency "60" or "20". The by_settlement layers retain the original
    three-objective decision and add matched medians and execution changes. The
    common_four layers show the original diagnostics on the smaller intersection.
    A rights scenario has its own label and cannot change the original decision.
    """
    groups, comparisons = {}, {}
    try:
        _contract(result)
        names = result["names"]
        windows = [result["continuous"], *result["windows"]]
        with localcontext(Context(prec=256)) as ctx:
            ctx.traps[Inexact] = True
            grids = [_index(window, names) for window in windows]
            _check_scenario(windows, result.get("non_subscription"))
            for name, freq in product(names, pairs.INTERVALS):
                rows = [
                    [_group(grid[name, freq, a, b], a, b) for a, b in SCENARIOS]
                    for grid in grids
                ]
                groups.setdefault(name, {})[str(freq)] = dict(continuous=rows[0], windows=rows[1:])
            tests = [(name, BASE) for name in names if name not in ("old", BASE)]
            tests.extend((a, b) for a, b in EXTRA_PAIRS if a in names and b in names)
            for (name, baseline), freq in product(tests, pairs.INTERVALS):
                bucket = comparisons.setdefault(name, {}).setdefault(baseline, {})
                bucket[str(freq)] = _compare(result, grids, name, baseline, freq)
    except (DecimalException, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("incomplete pure-stock comparison evidence") from exc
    return dict(
        version=VERSION, source_version=result["version"], plan=result["plan"], baseline=BASE,
        primary=result["rules"]["primary"], tariff="huaxin", fees_sha256=paired.PERSONAL_FEES,
        signal_primary=result["rules"].get("signal_primary"),
        exits=deepcopy(result["rules"].get("exits", {})),
        non_subscription=deepcopy(result.get("non_subscription")), **rights.FLAGS,
        automatic_promotion=False, planned=len(pairs.OFFSETS), required_triple=pairs.REQUIRED,
        groups=groups, comparisons=comparisons,
        **({
            k: result["rules"][k]
            for k in ("requested_primary", "primary_tested", "diagnostic_only", "peer_scope_sha256")
        } if result["version"] == peers.VERSION else {}),
    )
