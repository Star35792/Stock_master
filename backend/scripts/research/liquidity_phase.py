"""Read-only attribution of the original L base accounts. No new signals or resets."""

import csv
import io
import json
import re
from collections import Counter
from datetime import date
from decimal import Context, Decimal as D, localcontext
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from scripts.research import (
    liquidity_exit_attribution as audit,
    liquidity_replay as sim,
    short_signal_attribution as attr,
)

run = sim.run
INITIAL = sim.book.ledger.INITIAL
INTERVAL = sim.book.INTERVAL
HASHES = ("equity_sha256", "orders_sha256", "fills_sha256")
TRADE_HEADER = (
    "仅供研究",
    "相位",
    "偏移",
    "代码",
    "名称(快照)",
    "入场行业",
    "信号日",
    "买入日",
    "买入价",
    "股数",
    "首个退出信号",
    "原因",
    "卖出日",
    "卖出价",
    "卖出股数",
    "持有交易日",
    "卖出拒单",
    "交易摩擦",
    "其中冲击",
    "派现",
    "补税",
    "净损益",
    "其中买入月净损益",
    "其中跨月后净损益",
    "对0减2中位差贡献元",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def centers(final):
    """Freeze the middle two terminal paths of each phase, also for every sub-period."""
    require(set(final) == set(run.OFFSETS), "incomplete offset grid")
    groups = {}
    for j in range(INTERVAL):
        ids = sorted((i for i in final if i % INTERVAL == j), key=lambda i: (final[i], i))
        require(len(ids) == 4, "unexpected phase size")
        groups[j] = tuple(ids[1:3])
    return groups


def weights(groups):
    return {i: D(sign) / 2 for j, sign in ((0, 1), (2, -1)) for i in groups[j]}


def replay(data, tape, original):
    """Only strict base books need traces. All other paths remain in the original archive."""
    days = list(tape)
    calendar = SimpleNamespace(
        days=days, listings=run.venue.fund.INDUSTRIES, suspended=(), events={}
    )
    picks = {d: ([(p.symbol, p.industry) for p in c.candidates("L")],) for d, c in tape.items()}
    bridge = run.ExecutionTape(picks, calendar, {})
    books = {}
    for i in run.OFFSETS:
        cfg = sim.book.ledger.Setup("L", INTERVAL, i, False, False)
        books[i] = sim.book.Account(cfg, calendar, days, trace=True)

    def needed(_):
        return {s for a in books.values() for s in a.required()}

    for lo, batch_days, batch in sim.batches(data, bridge, None, days, needed, 60):
        for day in batch_days:
            market = batch.day(day)
            for a in books.values():
                if day == run.venue.stocks.EX_DATE:
                    require(run.venue.stocks.SYMBOL not in a.required(), "issuer terms required")
                a.step(market, tape[day])
        if (lo + len(batch_days)) % run.BLOCK == 0:
            print("phase replay", batch_days[-1], flush=True)
    anchors = {sim.key(r): r for r in original["accounts"][0]["accounts"]}
    rows = {}
    for i, obj in books.items():
        row = json.loads(sim.encode(obj.record("base")))
        ref = anchors["L", False, "base", i]
        other = anchors["L", True, "base", i]
        require(
            sim.pairs.valid(row)
            and sim.comparable(row) == sim.comparable(ref)
            and all(row[k] == other[k] for k in HASHES),
            f"history mismatch {i}",
        )
        rows[i] = row
    return rows


def portions(moves, gap, buy_fee, sale_fee, tax):
    """The realized sale gap, fees and tax belong to the actual sale day."""
    result = [*moves, gap - sale_fee - tax]
    result[0] -= buy_fee
    return result


def mark(market, tape, t):
    moves, gap, _ = audit.explanation(market, tape, t, "L")
    a, b = market.index[t["bought"]], market.index[t["sold"]]
    buy = (
        sim.check.tariff("base")
        .quote(
            run.venue.asset(t["symbol"]),
            date.fromisoformat(t["bought"]),
            "buy",
            D(t["entry"]),
            t["quantity"],
        )
        .total_cost
    )
    steps = portions(moves, gap, buy, sum(t["fees"].values()) - buy, t["tax"])
    require(sum(steps) == t["net"], "trade net")
    return dict(zip(market.dates[a : b + 1], steps, strict=True))


def check_days(trace, daily):
    previous = INITIAL
    for d, nav, *_ in trace:
        require(D(nav) - previous == daily[d], f"unbalanced day {d}")
        previous = D(nav)
    require(sum(daily.values()) == previous - INITIAL, "unbalanced calendar")


def attribute(data, tape, rows):
    traded = sorted({f[2] for r in rows.values() for f in r["trace"]["fills"]})
    with sim.screen.connect(data) as con:
        market = attr.inputs(con, traded)
        labels = dict(
            con.execute(
                "SELECT symbol,name FROM market.security WHERE symbol IN (SELECT unnest(?))",
                [traded],
            ).fetchall()
        )
    dates = list(map(str, tape))
    require(dates == market.dates[-len(tape) :], "unverified trading calendar")
    trades, changes = {}, {}
    for i, row in rows.items():
        trips = audit.validate(market, tape, row)
        daily = Counter(dict.fromkeys(dates, D()))
        for t in trips:
            t["marks"] = mark(market, tape, t)
            daily.update(t["marks"])
        check_days(row["trace"]["daily"], daily)
        trades[i] = trips
        changes[i] = daily
    return trades, changes, labels


def analyze(data, tape, facts, original):
    run.study.verify_plan()
    require(
        sim.screen.sealed(data) == original["source"]
        and sim.encode(facts) == sim.encode(original["factors"])
        and run.breadth(tape) == original["coverage"],
        "incorrect frozen inputs",
    )
    rows = replay(data, tape, original)
    trades, changes, labels = attribute(data, tape, rows)
    require(sim.screen.sealed(data) == original["source"], "snapshot changed")
    final = {i: D(row["final"]) for i, row in rows.items()}
    groups = centers(final)
    return SimpleNamespace(
        rows=rows,
        trades=trades,
        changes=changes,
        labels=labels,
        dates=list(map(str, tape)),
        final=final,
        groups=groups,
        weight=weights(groups),
    )


def trade_rows(result):
    yield TRADE_HEADER
    for i in run.OFFSETS:
        for t in result.trades[i]:
            s = t["symbol"]
            label = result.labels.get(s) or s
            if label.lstrip().startswith(("=", "+", "-", "@")):
                label = "'" + label
            month = sum(v for d, v in t["marks"].items() if d[:7] == t["bought"][:7])
            yield (
                "是",
                i % INTERVAL,
                i,
                s,
                label,
                t["evidence"][0],
                t["signal"],
                t["bought"],
                t["entry"],
                t["quantity"],
                t["exit_intent"],
                attr.EXIT[t["reason"]],
                t["sold"],
                t["sale"],
                t["sold_quantity"],
                t["sessions"],
                t["retries"],
                sum(t["fees"].values()),
                t["fees"]["impact"],
                t["gross"],
                t["tax"],
                t["net"],
                month,
                t["net"] - month,
                t["net"] * result.weight.get(i, 0),
            )


def calendar_rows(result):
    yield (
        "仅供研究",
        "交易日",
        "连续段",
        "0减2当日差元",
        "累计差百分点",
        *(f"相位{j}中间两户均值元" for j in result.groups),
        *(f"偏移{i}净损益元" for i in run.OFFSETS),
    )
    total = D()
    for k, d in enumerate(result.dates):
        values = {i: result.changes[i][d] for i in run.OFFSETS}
        means = [(values[i] + values[j]) / 2 for i, j in result.groups.values()]
        delta = means[0] - means[2]
        total += delta
        yield ("是", d, 1 + k // run.BLOCK, delta, 100 * total / INITIAL, *means, *values.values())
    require(total == sum(result.final[i] * w for i, w in result.weight.items()), "median bridge")


def export(stamp, result):
    require(re.fullmatch(r"[0-9]{8}-[0-9]{4}", stamp), "timestamp")
    for tag, records in (("trades", trade_rows), ("daily", calendar_rows)):
        output = io.StringIO(newline="")
        csv.writer(output).writerows(records(result))
        blob = output.getvalue().encode("utf-8-sig")
        path = run.FOLDER / f"{stamp}-liquidity-phase-{tag}.csv"
        require(len(blob) <= run.LIMIT, "oversize")
        if not path.exists():
            with path.open("xb") as file:
                file.write(blob)
        require(path.read_bytes() == blob, "different archive")
        print(path.name, sim.sha(path), len(blob))
    for j, ids in result.groups.items():
        totals = [result.final[i] for i in run.OFFSETS if i % INTERVAL == j]
        print(j, ids, (median(totals) - INITIAL) * 100 / INITIAL)


def main(stamp):
    with localcontext(Context(prec=28)):
        data = Path("data").resolve(strict=True)
        original = sim.original()[0]
        require(sim.screen.sealed(data) == original["source"], "different market")
        export(stamp, analyze(data, *run.panel.build(data), original))
