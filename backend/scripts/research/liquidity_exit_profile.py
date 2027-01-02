"""Same-entry comparisons at common sale horizons. Cash outcomes are never forward-filled."""

from collections import Counter, defaultdict
from decimal import Decimal as D
from statistics import mean, median

from scripts.research import liquidity_exit_events as ev

stats, run = ev.run.panel.prior, ev.run
MAIN = ev.MIN_SPAN
ARMS = ("L", "ML")
MEASURES = (*ARMS, "L-ML")
HEAD = (
    "仅供研究", "成本", "样本", "从第几日后", "至第几日", "序列", "共同信号日", "L股票日",
    "ML股票日", "两边相同股票日", "L末日活跃", "L末日已知", "L末日未知", "L末日延迟",
    "ML末日延迟", "累计均值bp", "累计下界bp", "累计上界bp", "新增均值bp", "新增下界bp",
    "新增上界bp", "新增中位bp", "新增为正日数", "剔除第4段新增bp",
    *(f"第{i+1}段新增bp" for i in range(6)), *(f"第{i+1}段信号日" for i in range(6)),
)
COSTS = {"F": "个人费率", "base": "基础", "stress": "压力"}
LABELS = {"fixed": "共同队列", "interval": "分段", "tail": "逐日可用"}


def eligible(t, end):
    return (t["status"] == "filled" and len(t["outcomes"]) >= end
            and all(t["outcomes"][:end]) and t["outcomes"][-1] is not None)


def coverage(events, fee, side):
    census, durations, status, failures = Counter(), Counter(), Counter(), Counter()
    dates = set()
    for row in events:
        if not row[side]:
            continue
        dates.add(row["i"])
        t = row["trials"][fee]
        status[t["status"]] += 1
        durations[row["cap"]] += 1
        census["planned"] += row["cap"]
        if t["status"] != "filled":
            census["no_purchase"] += row["cap"]
            continue
        census["common_before_pairing"] += eligible(t, MAIN)
        census["too_short"] += row["cap"] < MAIN
        for k, v in enumerate(t["outcomes"], 1):
            if v is None:
                failures[t["exceptions"][str(k)][0]] += 1
                census["failed"] += 1
                continue
            census["completed"] += 1
            census["delayed"] += v[0] > k
            census["longest_delay"] = max(census["longest_delay"], v[0]-k)
            census["oldest"] = max(census["oldest"], v[0])
    if census["planned"] != census["no_purchase"]+census["completed"]+census["failed"]:
        raise ValueError("unattributed opportunities")
    return dict(census, status=status, durations=durations, failure=failures, dates=len(dates))


def distribution(vals):
    if not vals:
        return dict(n=0)
    segments = [[x for i, x in vals.items() if i//run.BLOCK == j] for j in range(6)]
    return dict(
        n=len(vals), avg=stats.avg(list(vals.values())), ci=stats.hac(vals, lag=25),
        med=stats.rounded(median(vals.values())), positive=sum(v > 0 for v in vals.values()),
        ex4=stats.avg([x for i, x in vals.items() if i//run.BLOCK != 3]),
        parts=[stats.avg(block) for block in segments], sizes=list(map(len, segments)),
    )


def observe(row, fee, start, end, fixed):
    trial = row["trials"][fee]
    k = row["cap"] if end == "H" else end
    if trial["status"] != "filled" or k > row["cap"] or (fixed and not eligible(trial, MAIN)):
        return None
    paths = trial["outcomes"]
    now = paths[k-1]
    previous = paths[start-1] if start else (0, D())
    if now is None or previous is None:
        return None
    notional = D(trial["price"])*trial["quantity"]
    return (
        D(now[1])*10000/notional, (D(now[1])-D(previous[1]))*10000/notional,
        now[0] > k, row["activity"][k-1], k,
    )


def contrast(events, fee, start, end, kind):
    """Only dates with at least one valid stock on both sides. No stock reweighting across dates."""
    grid = defaultdict(lambda: ([], []))
    for row in events:
        result = observe(row, fee, start, end, kind != "tail")
        if result is None:
            continue
        for idx, side in enumerate(ARMS):
            if row[side]:
                grid[row["i"]][idx].append((row["symbol"], *result))
    values = {key: ({}, {}) for key in MEASURES}
    counts, ages = Counter(), Counter()
    for day, (left, right) in grid.items():
        if not left or not right:
            continue
        counts["days"] += 1
        counts["overlap"] += len({t[0] for t in left} & {t[0] for t in right})
        for obs in left:
            counts["active"] += obs[4] == "1"
            counts["known"] += obs[4] != "?"
            ages[obs[5]] += 1
        for name, stocks in zip(ARMS, (left, right), strict=True):
            counts[name] += len(stocks)
            counts[name+"_delay"] += sum(obs[3] for obs in stocks)
            for j in range(2):
                values[name][j][day] = mean(obs[j+1] for obs in stocks)
        for j in range(2):
            values["L-ML"][j][day] = values["L"][j][day]-values["ML"][j][day]
    series = {
        k: dict(level=distribution(v[0]), change=distribution(v[1])) for k, v in values.items()
    }
    return dict(kind=kind, start=start, end=end, counts=counts, ages=ages, series=series)


def summarize(events, fee):
    if fee not in COSTS:
        raise ValueError("unknown scenario")
    rows = [contrast(events, fee, k-1, k, "fixed") for k in range(1, MAIN+1)]
    rows.extend(contrast(events, fee, lo, hi, "interval")
                for lo, hi in ((0, 5), (5, 10), (10, 15), (MAIN, "H")))
    if len({tuple(r["counts"][k] for k in ("days", "L", "ML", "overlap")) for r in rows}) != 1:
        raise ValueError("different matched populations")
    if not rows[0]["counts"]["days"]:
        raise ValueError("no common sample")
    rows.extend(contrast(events, fee, k-1, k, "tail")
                for k in range(MAIN+1, max(r["cap"] for r in events)+1))
    return dict(rows=rows, coverage={s: coverage(events, fee, s) for s in ARMS})


def table(profiles):
    for fee, profile in profiles.items():
        for item in profile["rows"]:
            c = item["counts"]
            for name, series in item["series"].items():
                a, b = series["level"], series["change"]
                yield (
                    "是", COSTS[fee], LABELS[item["kind"]], item["start"], item["end"], name,
                    c["days"], c["L"], c["ML"], c["overlap"], c["active"], c["known"],
                    c["L"]-c["known"], c["L_delay"], c["ML_delay"],
                    a.get("avg"), *(a.get("ci") or (None, None)),
                    b.get("avg"), *(b.get("ci") or (None, None)), b.get("med"), b.get("positive"),
                    b.get("ex4"), *b.get("parts", [None]*6), *b.get("sizes", [0]*6),
                )


def early_coverage(events, fee):
    """Post-hoc sample check only. Retain short holiday months and ignore outcomes after D10."""
    survivors = []
    for e in events:
        trial = e["trials"][fee]
        if (trial["status"] == "filled" and e["cap"] >= 10
                and all(trial["outcomes"][:10])):
            survivors.append(e)
    result = []
    for start, end in ((0, 5), (5, 10)):
        paired = contrast(survivors, fee, start, end, "tail")
        daily = defaultdict(list)
        for row in survivors:
            if row["L"]:
                daily[row["i"]].append(observe(row, fee, start, end, False)[1])
        solo = distribution({day: mean(pnl) for day, pnl in daily.items()})
        result.append(dict(
            start=start, end=end, paired=paired["counts"],
            L=paired["series"]["L"]["change"], relative=paired["series"]["L-ML"]["change"],
            solo=solo, solo_n=sum(map(len, daily.values())),
        ))
    return result


def by_activity(events, fee):
    """Descriptive only. Compare subsequent returns at registered boundaries, no new policy."""
    pool = defaultdict(lambda: ([], []))
    for row in events:
        if eligible(row["trials"][fee], MAIN):
            for j, name in enumerate(ARMS):
                if row[name]:
                    pool[row["i"]][j].append(row)
    output = []
    for start, end in ((5, 10), (10, 15), (15, "H")):
        counts, daily = Counter(), {"1": {}, "0": {}, "difference": {}}
        for i, (left, right) in pool.items():
            if not left or not right:
                continue
            groups = defaultdict(list)
            for row in left:
                state = row["activity"][start-1]
                counts[state] += 1
                groups[state].append(observe(row, fee, start, end, True)[1])
            if groups["1"] and groups["0"]:
                for state in ("1", "0"):
                    counts["matched_"+state] += len(groups[state])
                    daily[state][i] = mean(groups[state])
                daily["difference"][i] = daily["1"][i]-daily["0"][i]
        output.append(dict(start=start, end=end, counts=counts,
                           changes={k: distribution(v) for k, v in daily.items()}))
    return output
