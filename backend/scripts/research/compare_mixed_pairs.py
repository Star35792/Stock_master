"""Read-only paired diagnostics for already authenticated mixed-account JSON results."""

import json
from decimal import Decimal as D, DecimalException, Inexact, localcontext
from hashlib import sha256
from math import prod

from scripts.research import mixed_account_metrics as metrics, mixed_account_pairs as pairs

VERSION = "mixed_four_way_pairs_v1"
# Same 1303 calendar, actual first signals, annual boundaries and fee contracts.
CLOCK = "895d458d18491db1258289b1a3b3b2f2b32c114ad1a45784805425cd7bda31b1"
FEES = "782b019685ee712c6d500f9b9e2c0b759ce65dbb15418cc177949d8e446d0cdf"
PERSONAL_FEES = "43eafca76895a57c6d47afeba6fa3579eab200402ca44930b4f64f7d0cc4a03f"
YEARS = (
    (
        ("2021-01-18", "2021-12-31", 233), ("2022-01-04", "2022-12-30", 242),
        ("2023-01-03", "2023-12-29", 242), ("2024-01-02", "2024-12-31", 242),
        ("2025-01-02", "2025-12-31", 243), ("2026-01-05", "2026-12-25", 238),
    ),
    (("2021-01-18", "2021-12-31", 233), ("2022-01-04", "2022-01-12", 7)),
    (("2022-01-13", "2022-12-30", 235), ("2023-01-03", "2023-01-09", 5)),
    (("2023-01-10", "2023-12-29", 237), ("2024-01-02", "2024-01-04", 3)),
    (("2024-01-05", "2024-12-31", 239), ("2025-01-02", "2025-01-02", 1)),
    (("2025-01-03", "2025-12-29", 240),),
    (("2025-12-30", "2025-12-31", 2), ("2026-01-05", "2026-12-25", 238)),
)


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _check(result, name, baseline, interval, *, schedule="legacy"):
    if schedule not in ("legacy", "huaxin"):
        raise ValueError("unknown comparison tariff")
    required = PERSONAL_FEES if schedule == "huaxin" else FEES
    names = result["names"]
    if (
        not isinstance(names, list) or name not in names or baseline not in names
        or name == baseline or type(interval) is not int or interval not in pairs.INTERVALS
        or result["intervals"] != list(pairs.INTERVALS)
        or result["offsets"] != list(pairs.OFFSETS) or pairs.REQUIRED != 11
        or any(type(x) is not int for x in result["intervals"]+result["offsets"])
        or result["pairs_version"] != pairs.VERSION or result["metrics"] != metrics.VERSION
        or any(not isinstance(result[k], str) or not result[k].strip() for k in ("version", "plan"))
        or result["capital"] != "50000"
        or result["research_only"] is not True or result["ex_post"] is not True
        or result["pit_verified"] is not False or result["tradability_verified"] is not False
        or result["survivorship_bias_resolved"] is not False
        or result.get("automatic_promotion", False) is not False or len(result["windows"]) != 6
        or result["data"]["common_calendar"] != result["continuous"]["calendar_sha256"]
        or _digest(result["costs"]) != required
        or not isinstance(result.get("rules", {}), dict)
        or result.get("rules", {}).get("tariff", "legacy") != schedule
    ):
        raise ValueError("unverified paired-account settings, calendar or costs")


def _returns(row, outcome, spans, sessions):
    if isinstance(outcome, str):
        n = row["completed_closes"]
        if type(n) is not int or not 0 <= n <= sessions or "years" in row or "final" in row:
            raise ValueError("ambiguous blocked account")
        return None
    if (
        type(row["observations"]) is not int or row["observations"] != sessions
        or "completed_closes" in row
        or pairs._number(row["final"]) != (1+outcome.total)*50000
        or len(row["years"]) != len(spans)
    ):
        raise ValueError("inconsistent final capital or date coverage")
    returns = []
    for part, span in zip(row["years"], spans, strict=True):
        rate = pairs._number(part["total"])
        if (
            (part["year"], part["start"], part["end"], part["sessions"]) != span
            or type(part["year"]) is not int or type(part["sessions"]) is not int or rate <= -1
        ):
            raise ValueError("misaligned calendar-year return")
        returns.append(rate)
    # Each archived annual ratio is rounded independently at 28 significant digits.
    # This tolerance is only for reconciliation. Comparisons below remain exact.
    gross = 1+outcome.total
    if abs(prod(1+x for x in returns)-gross) > D("1e-26")*max(1, gross):
        raise ValueError("annual returns do not reconcile to net total")
    return returns


def _layer(left, right, offsets, supplemental, stress, spans):
    lhs, rhs = [left[i][0] for i in offsets], [right[i][0] for i in offsets]
    values = pairs._deltas(lhs, rhs)
    for key in ("median_total", "median_drawdown", "worst_drawdown"):
        values["baseline_"+key] = values.pop("old_"+key)
    double = [
        i for i, x, y in zip(offsets, lhs, rhs, strict=True)
        if x.total > y.total and x.drawdown > y.drawdown
    ]
    annual = []
    for j, (year, start, end, sessions) in enumerate(spans):
        diffs = [left[i][1][j]-right[i][1][j] for i in offsets]
        annual.append(dict(
            year=year, start=start, end=end, sessions=sessions,
            median_total_delta=pairs._median(diffs), better_total=sum(d > 0 for d in diffs),
        ))
    return dict(
        supplemental=supplemental, stress=stress, paired=len(offsets),
        offsets=offsets.copy(), double_offsets=double, **values,
        meets_thresholds=(
            values["at_least_11"] and values["tail_ok"]
            and values["median_total_delta"] > 0 and values["median_drawdown_delta"] > 0
        ),
        **({"years": annual} if spans else {}),
    )


def _window(window, w, names, name, baseline, interval):
    rows = window["accounts"]
    grid = pairs._grid(rows, names)
    spans = [(int(a[:4]), a, b, n) for a, b, n in YEARS[w]]
    sessions = window["sessions"]
    first, selected = {}, {}
    for row in rows:
        i = row["offset"]
        if first.setdefault(i, row["first_signal"]) != row["first_signal"]:
            raise ValueError("different first signals for an actual offset")
        key = row["name"], row["interval"], row["supplemental"], row["stress"]
        outcome = grid[key][i]
        annual = _returns(row, outcome, spans, sessions)
        if key[0] in (name, baseline) and key[1] == interval:
            group = selected.setdefault(key, {})
            if annual is not None:
                group[i] = outcome, annual

    clock = [
        window["start"], window["end"], sessions, window["calendar_sha256"],
        [first[i] for i in pairs.OFFSETS], spans,
    ]
    shared = {
        extra: set.intersection(*(
            set(selected[arm, interval, extra, stress])
            for arm in (name, baseline) for stress in pairs.FLAGS
        )) for extra in pairs.FLAGS
    }
    common = sorted(shared[False] & shared[True])
    by_settlement, common_four, blocked = [], [], []
    wins = set(common)
    for extra in pairs.FLAGS:
        for stress in pairs.FLAGS:
            left, right = (selected[arm, interval, extra, stress] for arm in (name, baseline))
            args = (extra, stress, spans if not w else ())
            by_settlement.append(_layer(left, right, sorted(shared[extra]), *args))
            paired = _layer(left, right, common, *args)
            common_four.append(paired)
            wins.intersection_update(paired["double_offsets"])
            blocked.append(dict(
                supplemental=extra, stress=stress, candidate=len(pairs.OFFSETS)-len(left),
                baseline=len(pairs.OFFSETS)-len(right),
            ))
    return clock, dict(
        window=w, start=window["start"], end=window["end"], sessions=sessions,
        blocked=blocked, by_settlement=by_settlement, common_four=common_four,
        common_offsets=common, common_double_offsets=sorted(wins), common_double=len(wins),
    )


def compare(result, name, baseline, interval=60, *, schedule="legacy"):
    """Match same-frequency arms within one verified result. No archive access or promotion."""
    try:
        _check(result, name, baseline, interval, schedule=schedule)
        windows = [result["continuous"], *result["windows"]]
        with localcontext(prec=256) as ctx:
            ctx.traps[Inexact] = True
            records = [
                _window(window, w, result["names"], name, baseline, interval)
                for w, window in enumerate(windows)
            ]
        if _digest([c for c, _ in records]) != CLOCK:
            raise ValueError("unexpected mixed-account date or offset grid")
    except (DecimalException, KeyError, TypeError) as exc:
        raise ValueError("incomplete or inexact mixed-account comparison") from exc
    return dict(
        version=VERSION, source_version=result["version"], plan=result["plan"],
        **({"tariff": schedule, "fees_sha256": PERSONAL_FEES} if schedule != "legacy" else {}),
        research_only=True, ex_post=True, automatic_promotion=False,
        name=name, baseline=baseline, interval=interval, planned=len(pairs.OFFSETS),
        required_double=pairs.REQUIRED, clock_sha256=CLOCK,
        continuous=records[0][1], windows=[r for _, r in records[1:]],
    )


OBJECTIVES_VERSION = "mixed_three_objectives_v1"


def _sharpe(layer, ratios):
    """Compare Sharpe only where defined, including starts that do not win on return."""
    key = layer["supplemental"], layer["stress"]
    pairs_by_offset = {i: ratios[(*key, i)] for i in layer["offsets"]}
    valid = {i: v for i, v in pairs_by_offset.items() if None not in v}
    diffs = {i: x-y for i, (x, y) in valid.items()}
    wins = [i for i in layer["double_offsets"] if i in diffs and diffs[i] > 0]
    middle = pairs._median(list(diffs.values()))
    return dict(
        sharpe_paired=len(valid), sharpe_offsets=list(valid),
        median_sharpe=pairs._median([x for x, _ in valid.values()]),
        baseline_median_sharpe=pairs._median([y for _, y in valid.values()]),
        median_sharpe_delta=middle, better_sharpe=sum(v > 0 for v in diffs.values()),
        triple_offsets=wins, triple=len(wins),
        meets_three=(
            layer["meets_thresholds"] and len(wins) >= pairs.REQUIRED
            and middle is not None and middle > 0
        ),
    )


def _objectives(window, summary, name, baseline, interval):
    left, right = {}, {}
    for row in window["accounts"]:
        if row["name"] not in (name, baseline) or row["interval"] != interval or "blocked" in row:
            continue
        side = left if row["name"] == name else right
        value = row["sharpe"]
        side[row["supplemental"], row["stress"], row["offset"]] = (
            None if value is None else pairs._number(value)
        )
    ratios = {k: (left[k], right[k]) for k in left.keys() & right.keys()}
    for layers in (summary["by_settlement"], summary["common_four"]):
        for layer in layers:
            layer.update(_sharpe(layer, ratios))
    common = set.intersection(*(set(x["triple_offsets"]) for x in summary["by_settlement"]))
    if common != set.intersection(*(set(x["triple_offsets"]) for x in summary["common_four"])):
        raise ValueError("inconsistent common starts for three objectives")
    summary.update(
        common_triple_offsets=sorted(common), common_triple=len(common),
        meets_three=(
            len(common) >= pairs.REQUIRED
            and all(x["meets_three"] for x in summary["by_settlement"])
        ),
    )


def objectives(result, name, baseline, interval=60, *, schedule="legacy"):
    """Add the three-objective diagnostic to a *new* report, preserving compare() v1.

    Use both fee schedules' common offsets within each settlement for the point
    estimates and tail. Count only the intersection of strict improvements across
    all four settings against the original 20 planned starts. Never promote.
    """
    report = compare(result, name, baseline, interval, schedule=schedule)
    try:
        with localcontext(prec=256) as ctx:
            ctx.traps[Inexact] = True
            for window, summary in zip(
                [result["continuous"], *result["windows"]],
                [report["continuous"], *report["windows"]], strict=True,
            ):
                _objectives(window, summary, name, baseline, interval)
    except (DecimalException, KeyError, TypeError) as exc:
        raise ValueError("incomplete or inexact three-objective comparison") from exc
    report.update(
        version=OBJECTIVES_VERSION, pairs_report=VERSION, required_triple=pairs.REQUIRED,
    )
    return report
