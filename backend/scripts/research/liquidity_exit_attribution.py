"""Age attribution in the original L book and cash decomposition of changes to that book."""

from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D

from app.backtest.cash_fees import money
from scripts.research import liquidity_exit_check as check, short_signal_attribution as attr

sim, run, rules = check.sim, check.run, check.rules
AGE_HEAD = (
    "仅供研究", "成本", "起点", "第几个持有交易日", "在场笔数", "卖出笔数", "持有盯市含权益元",
    "卖出开盘差额元", "买费元", "卖费元", "分红补税元", "净贡献元", "盈利次数",
    *(f"连续第{i+1}段净贡献元" for i in range(6)),
)
PAIR_HEAD = (
    "仅供研究", "成本", "起点", "对比L", "同买入同股数笔数", "其中改变卖日笔数", "同数量净差元",
    "同买入不同股数笔数", "不同数量净差元", "候选独有笔数", "候选独有净额元", "L独有笔数",
    "L独有净额元", "同买入等股数以外净差元", "总净差元", "候选平均持有交易日",
    "L平均持有交易日", "候选卖出拒单", "L卖出拒单",
)


def active(reading):
    if reading is None or reading.adjusted is None or reading.shock is None:
        return False
    return min(reading.ratio-1, reading.adjusted, reading.shock) > 0


def explanation(market, tape, trade, name):
    """Re-derive the first signal from daily closes, independent of ExitLot and trigger()."""
    if name != "L" and name not in rules.ARMS:
        raise ValueError("not an original L entry")
    sym, start, end = trade["symbol"], trade["bought"], trade["sold"]
    dates = market.dates
    a, b = market.index[start], market.index[end]
    deadline = str(sim.check.deadline(date.fromisoformat(start)))
    latest = bisect_right(dates, deadline)-3 if deadline <= dates[-1] else len(dates)
    size, cash = trade["quantity"], D()
    cost = previous = D(trade["entry"])*size
    weak, delayed, marked, close, intent = 0, 0, [], None, None
    for i in range(a, b):
        day, age = dates[i], i-a+1
        for _, dividend, bonus in market.actions.get((sym, day), ()):
            cash += money(dividend*size)
            size += int(size*bonus)
        if (sym, day) not in market.halts:
            close = market.bars[sym, day][1]
        value = close*size+cash
        marked.append(value-previous)
        previous = value
        if intent:
            continue
        frame = tape[date.fromisoformat(day)]
        trend, reading = frame.trend.get(sym), frame.evidence.get(sym)
        confirmed = weak >= 2
        weak = weak+1 if trend is not None and trend <= 0 else 0
        if i+1 >= latest:
            intent = (day, "month")
        elif i+1 >= len(dates)-3:
            intent = (day, "end")
        elif name == "J" and confirmed and trend is None:
            intent = (day, "trend")
        elif name != "U" and weak >= 2:
            if name == "J" and active(reading):
                delayed += 1
            else:
                intent = (day, "trend")
        elif name == "W" and age >= 5 and reading and reading.ratio <= 1 and value <= cost:
            intent = (day, "fade")
        elif name.startswith("C") and age >= int(name[1:]):
            intent = (day, "cap")
    if (intent != (trade["exit_intent"], trade["reason"]) or size != trade["sold_quantity"]
            or cash != trade["gross"] or len(marked) != trade["sessions"]):
        raise ValueError(f"incorrect exit, date or action for {name}, {sym}, {start}: {intent}")
    return marked, (D(trade["sale"])-close)*size, delayed


def record_age(ages, market, fee, t, movements, gap):
    """Partition realized net P&L. The sale at the next opening goes to the last held close."""
    model, asset = sim.check.tariff(fee), run.venue.asset(t["symbol"])
    fee_in = model.quote(asset, date.fromisoformat(t["bought"]), "buy", D(t["entry"]),
                         t["quantity"]).total_cost
    fee_out = model.quote(asset, date.fromisoformat(t["sold"]), "sell", D(t["sale"]),
                          t["sold_quantity"]).total_cost
    if fee_in+fee_out != sum(t["fees"].values()):
        raise ValueError("cannot split transaction costs")
    a = market.index[t["bought"]]+run.venue.SAMPLE-len(market.dates)
    net = D()
    for k, move in enumerate(movements, 1):
        final = k == len(movements)
        entry_fee = fee_in if k == 1 else D()
        sale_fee, tax, overnight = (fee_out, t["tax"], gap) if final else (D(), D(), D())
        part = move-entry_fee+overnight-sale_fee-tax
        row = ages[k]
        row.update(
            open=1, sales=int(final), change=move, gap=overnight, entry=entry_fee,
            exit=sale_fee, tax=tax, net=part, wins=int(part > 0),
        )
        row[(a+k-1)//run.BLOCK] += move-entry_fee
        if final:
            row[(a+k)//run.BLOCK] += overnight-sale_fee-tax
        net += part
    if net != t["net"]:
        raise ValueError("unattributed round trip cash")


def validate(market, tape, row, ages=None):
    name, fee = row["name"], row["fee"]
    original = dict(row, name="L")
    trades = attr.audit(market, check.p.annotate(original), sim.check.examine(original))
    postponed = 0
    for t in trades:
        frame = tape[date.fromisoformat(t["signal"])]
        if (t["symbol"] not in {v.symbol for v in frame.candidates("L")}
                or sim.encode(t["evidence"]) != sim.encode(frame.evidence[t["symbol"]])):
            raise ValueError("changed L purchase")
        moves, gap, count = explanation(market, tape, t, name)
        postponed += count
        if ages is not None:
            record_age(ages, market, fee, t, moves, gap)
    if postponed != row["audit"].get("deferred_trend_days", 0):
        raise ValueError("unexpected deferrals")
    if ages is not None:
        blocks = sim.prior.signed_blocks([D(d[1]) for d in row["trace"]["daily"]])
        if (sum(x["net"] for x in ages.values()) != D(row["final"])-check.book.ledger.INITIAL
                or any(sum(r[j] for r in ages.values()) != v for j, v in enumerate(blocks))):
            raise ValueError("unallocated equity or window")
    return trades


def paired(left, right, delta):
    """Same-account counterfactual. Never treat a different quantity as a pure exit change."""
    def index(trades):
        values = {(t["symbol"], t["bought"]): t for t in trades}
        if len(values) != len(trades):
            raise ValueError("duplicate entry")
        return values

    a, b = index(left), index(right)
    both = a.keys() & b.keys()
    same = {k for k in both if a[k]["quantity"] == b[k]["quantity"]}
    if any(a[k]["entry"] != b[k]["entry"] or a[k]["signal"] != b[k]["signal"] for k in both):
        raise ValueError("different opening despite same symbol and day")
    changed = {k for k in same if a[k]["sold"] != b[k]["sold"]}
    direct = sum((a[k]["net"]-b[k]["net"] for k in same), D())
    resized = sum((a[k]["net"]-b[k]["net"] for k in both-same), D())
    added = sum((a[k]["net"] for k in a.keys()-both), D())
    removed = sum((b[k]["net"] for k in b.keys()-both), D())
    if (direct+resized+added-removed != delta
            or any(a[k]["net"] != b[k]["net"] for k in same-changed)):
        raise ValueError("unattributed portfolio difference")
    return dict(
        common=len(same), changed=len(changed), direct=direct, resize=len(both-same),
        adjusted=resized, new=len(a)-len(both), added=added, old=len(b)-len(both),
        removed=removed, other=delta-direct, delta=delta,
        mean_a=mean_age(left), mean_b=mean_age(right),
        rejects_a=sum(t["retries"] for t in left), rejects_b=sum(t["retries"] for t in right),
    )


def mean_age(trades):
    if not trades:
        return None
    return (D(sum(t["sessions"] for t in trades))/len(trades)).quantize(D("0.0001"))


def age_rows(market, tape, row):
    ages = defaultdict(Counter)
    trades = validate(market, tape, row, ages)
    if sorted(ages) != list(range(1, max(ages, default=0)+1)):
        raise ValueError("missing holding session")
    rows = []
    for k, r in sorted(ages.items()):
        rows.append((
            "是", attr.tables.SCENARIOS[row["fee"]], row["offset"], k,
            *(r[v] for v in ("open", "sales", "change", "gap", "entry", "exit", "tax", "net",
                             "wins", *range(6))),
        ))
    return trades, rows
