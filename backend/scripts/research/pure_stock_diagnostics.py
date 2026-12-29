"""Offline diagnostics on an authenticated pure-stock archive or its derived rights scenario.

Nothing here changes the frozen paired test. Currency amounts are CNY and returns
are fractions. All path counts are per scenario and exclude interrupted accounts.
"""

from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Context, Decimal as D, DecimalException, Inexact, localcontext
from itertools import combinations
from math import prod

from scripts.research import compare_pure_stock as report

VERSION = "pure_stock_diagnostics_v1"
number, median = report.pairs._number, report.pairs._median
_EMPTY = report.costs.holdings_sha256({})


def _from_journal(row):
    """Active policies buy a vacant seat and sell it in full, even after share grants."""
    journal = row["journal"]
    fills = []
    for signal, day, s, n, price in journal["entries"]:
        if type(n) is not int or n <= 0:
            raise ValueError("invalid journal purchase")
        fills.append((signal, day, s, n, None, price))
    for event in journal["exits"]:
        if event["filled"] is None:
            continue
        day, price = event["filled"]
        signal, n, _, executed, _ = event["orders"][-1]
        if type(n) is not int or n >= 0 or executed != day:
            raise ValueError("invalid journal sale")
        fills.append((signal, day, event["symbol"], n, None, price))
    if (
        len(fills) != row["trades"]
        or report.costs.execution_sha256(fills) != row["execution_sha256"]
    ):
        raise ValueError("journal does not match the execution path")
    owned = {}
    grants = report._count(row, "grants")
    for _, _, s, quantity, *_ in sorted(fills, key=lambda line: line[1]):
        if quantity > 0:
            if s in owned:
                raise ValueError("unexpected addition to an occupied seat")
            owned[s] = quantity
        else:
            bought = owned.pop(s, None)
            if bought is None or -quantity < bought or not grants and -quantity != bought:
                raise ValueError("unmatched or partial journal exit")
    if not grants and report.costs.holdings_sha256(owned) != row["holdings_sha256"]:
        raise ValueError("terminal holdings and journal differ")
    return tuple(sorted(owned))


def _codes(row):
    """Only an empty digest identifies a code set without a trace or active journal."""
    terminal = _from_journal(row) if "journal" in row else None
    if "trace" in row:
        held = {s: n for s, (n, _) in row["trace"]["holdings"].items()}
        if (
            report.costs.holdings_sha256(held) != row["holdings_sha256"]
            or terminal is not None and terminal != tuple(sorted(held))
        ):
            raise ValueError("terminal holdings and trace differ")
        terminal = tuple(sorted(held))
    if terminal is not None:
        if bool(terminal) == (row["holdings_sha256"] == _EMPTY):
            raise ValueError("inconsistent empty holdings")
        return terminal
    return () if row["holdings_sha256"] == _EMPTY else None


def _paths(rows, supplemental, stress, calendar=None):
    accounts = {i: row for i, row in sorted(rows.items()) if "blocked" not in row}
    membership, symbols, unknown = defaultdict(list), Counter(), []
    baskets, last_buys, delays = [], [], []
    journals = never_sold = 0
    for i, row in accounts.items():
        if not report.costs.SHA.fullmatch(row["equity_sha256"]):
            raise ValueError("unverified equity path")
        codes = _codes(row)
        if codes is None:
            unknown.append(i)
        else:
            membership[codes].append(i)
            symbols.update(codes)
            baskets.append(set(codes))
        if "journal" in row:
            journals += 1
            if entries := row["journal"]["entries"]:
                last = max(v[1] for v in entries)
                last_buys.append(last)
                never_sold += not any(v["filled"] for v in row["journal"]["exits"])
                if calendar is not None:
                    if calendar[last] <= i:
                        raise ValueError("purchase executed before the first auction")
                    delays.append(D(calendar[last]-i))
    return dict(
        supplemental=supplemental, stress=stress, offsets=list(accounts),
        complete=len(accounts), blocked=len(rows)-len(accounts),
        blocked_reasons=dict(sorted(Counter(
            row["blocked"] for row in rows.values() if "blocked" in row
        ).items())),
        unique_executions=len({v["execution_sha256"] for v in accounts.values()}),
        unique_equity_paths=len({v["equity_sha256"] for v in accounts.values()}),
        unique_holdings=len({v["holdings_sha256"] for v in accounts.values()}),
        code_sets_known=len(accounts)-len(unknown), unknown_code_offsets=unknown,
        unique_code_sets=len(membership) if membership else None,
        unique_symbols=len(symbols) if membership else None,
        median_shared_symbols=median([D(len(a & b)) for a, b in combinations(baskets, 2)]),
        journal_accounts=journals, bought=len(last_buys), bought_never_sold=never_sold,
        last_buy_date=max(last_buys, default=None), median_last_buy_lag=median(delays),
        latest_buy_lag=max(delays, default=None),
        terminal_sets=[
            dict(symbols=list(keys), offsets=offsets)
            for keys, offsets in sorted(membership.items())
        ],
        symbol_accounts=dict(sorted(symbols.items(), key=lambda item: (-item[1], item[0]))),
    )


def _leave_one_out(paired):
    """Drop one calendar factor from both archived paths. Keep every other realized factor."""
    def retained(row, excluded):
        return prod(
            (1+number(part["total"]) for k, part in enumerate(row["years"]) if k != excluded),
            start=D(1),
        )

    result = []
    for j, (start, end, sessions) in enumerate(report.paired.YEARS[0]):
        diffs = [retained(left, j)-retained(right, j) for left, right in paired]
        result.append(dict(
            omitted_year=int(start[:4]), start=start, end=end, sessions=sessions,
            paired=len(diffs), median_total_delta=median(diffs),
            better_total=sum(x > 0 for x in diffs),
        ))
    return result


def _extend(layer, left, right, continuous):
    """Match the existing point estimates, not all individually complete accounts."""
    offsets = layer["offsets"]
    aligned = [(left[i], right[i]) for i in offsets]
    before, saved, market = [], [], []
    contributions = Counter()
    for a, b in aligned:
        # Both amounts already include the costs and any debited dividend tax.
        # The difference in pending tax is disclosed separately, never added back.
        net, friction, tax, cash = (
            number(a[k])-number(b[k]) for k in ("final", "friction", "tax", "stock_gross")
        )
        before.append(net+friction+tax)
        saved.append(-friction-tax)
        market.append(before[-1]-cash)
        contributions.update(dict(
            net_delta=net, price_and_shares_delta=market[-1], gross_dividend_delta=cash,
            friction_saved=-friction, dividend_tax_saved=-tax,
        ))
    # Sums reconcile exactly. These overlapping starts do not represent pooled capital.
    layer["paired_sums"] = dict(contributions) if aligned else None
    layer["median_friction_tax_saved"] = median(saved)
    layer["median_price_and_shares_delta"] = median(market)
    for field in ("annual_vol", "downside_vol"):
        available = [
            number(a[field])-number(b[field]) for a, b in aligned if field in a and field in b
        ]
        layer[field+"_paired"] = len(available)
        layer["median_"+field+"_delta"] = median(available)
    layer["median_pre_friction_tax_net_delta"] = median(before)
    layer["median_pre_friction_tax_total_delta"] = median(
        [x/report.account.INITIAL for x in before]
    )
    layer["better_before_friction_tax"] = sum(x > 0 for x in before)
    for key in ("total", "drawdown", "sharpe"):
        comparable = layer["sharpe_offsets"] if key == "sharpe" else offsets
        diffs = {i: number(left[i][key])-number(right[i][key]) for i in comparable}
        worst = min(diffs, key=diffs.get, default=None)
        layer[f"worst_{key}_delta_offset"] = worst
        layer[f"worst_{key}_delta"] = diffs.get(worst)
        if key == "drawdown":
            for prefix, side in (("", left), ("baseline_", right)):
                offset = min(offsets, key=lambda i: number(side[i][key]), default=None)
                layer[prefix+"worst_drawdown_offset"] = offset
                layer["drawdown_delta_at_"+prefix+"worst"] = diffs.get(offset)
    if continuous:
        layer["leave_one_year_out"] = _leave_one_out(aligned)


def _joint(comparisons):
    """A descriptive intersection over every requested baseline, not an additional gate."""
    tests = list(comparisons.values())

    def intersect(rows, prefix=""):
        values = {}
        for key, label in (("offsets", "paired"), ("sharpe_offsets", "sharpe_paired"),
                           ("triple_offsets", "triple")):
            offsets = sorted(set.intersection(*(set(v[prefix+key]) for v in rows)))
            values[prefix+key] = offsets
            values[prefix+label] = len(offsets)
        return values

    layers = []
    for i, (supplemental, stress) in enumerate(report.SCENARIOS):
        rows = [c["by_settlement"][i] for c in tests]
        layers.append(dict(supplemental=supplemental, stress=stress, **intersect(rows)))
    return dict(by_settlement=layers, **intersect(tests, "common_"))


def _period(window, period, names, interval):
    raw = defaultdict(dict)
    calendar = None
    for row in window["accounts"]:
        if calendar is None and "trace" in row and "daily" in row["trace"]:
            dates = [v[0] for v in row["trace"]["daily"]]
            if (
                len(dates) != window["sessions"] or dates != sorted(set(dates))
                or report.costs.digest(dates) != window["calendar_sha256"]
            ):
                raise ValueError("unmatched trading calendar in account trace")
            calendar = {day: i for i, day in enumerate(dates)}
        name = row["name"]
        if name in names and row["interval"] == interval:
            raw[name, row["supplemental"], row["stress"]][row["offset"]] = row
    groups = {
        name: [_paths(raw[name, a, b], a, b, calendar) for a, b in report.SCENARIOS]
        for name in names
    }
    for baseline, comparison in period.items():
        for layer in comparison["by_settlement"]:
            key = layer["supplemental"], layer["stress"]
            _extend(layer, raw[names[0], *key], raw[baseline, *key], not comparison["window"])
    return dict(
        start=window["start"], end=window["end"], sessions=window["sessions"],
        groups=groups, comparisons=period, joint=_joint(period),
    )


def diagnose(result, name, baselines=(report.BASE,), interval=60):
    """Recompute inclusion, point estimates and the original test for every comparison.

    Use already authenticated, normalized JSON. Groups include *all* completed starts,
    including starts absent from a particular pair. Comparisons use the exact original
    masks. Only the continuous period carries the calendar-year deletion sensitivity.
    """
    if isinstance(baselines, str):
        baselines = (baselines,)
    if not isinstance(baselines, (list, tuple)) or not baselines:
        raise ValueError("expected one or more ordered comparison names")
    names = (name, *baselines)
    try:
        report._contract(result)
        if (
            any(k not in result["names"] for k in names) or len(set(names)) != len(names)
            or type(interval) is not int or interval not in report.pairs.INTERVALS
        ):
            raise ValueError("invalid pure-stock comparison names or frequency")
        windows = [result["continuous"], *result["windows"]]
        report._check_scenario(windows, result.get("non_subscription"))
        with localcontext(Context(prec=256)) as context:
            context.traps[Inexact] = True
            grids = [report._index(w, result["names"]) for w in windows]
            tests = {}
            for other in baselines:
                test = report._compare(result, grids, name, other, interval)
                tests[other] = [test["continuous"], *test["windows"]]
            periods = [
                _period(w, {k: tests[k][i] for k in baselines}, names, interval)
                for i, w in enumerate(windows)
            ]
    except (DecimalException, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("incomplete pure-stock diagnostic evidence") from exc
    return dict(
        version=VERSION, source_version=result["version"], plan=result["plan"],
        name=name, baselines=list(baselines), interval=interval, capital=result["capital"],
        planned=len(report.pairs.OFFSETS), required_triple=report.pairs.REQUIRED,
        tariff="huaxin", fees_sha256=report.paired.PERSONAL_FEES,
        non_subscription=deepcopy(result.get("non_subscription")), **report.rights.FLAGS,
        automatic_promotion=False, continuous=periods[0], windows=periods[1:],
    )
