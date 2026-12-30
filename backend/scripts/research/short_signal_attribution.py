"""Reconcile representative, fully liquidated accounts to underlying share prices and actions."""

import argparse
import csv
import io
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from app.backtest.cash_fees import money
from scripts.research import short_signal_check as check, short_signal_tables as tables

run, screen = check.run, check.run.screen
EXIT = {"trend": "趋势失效", "month": "月限预留", "end": "期末清仓"}
HEAD = (
    "仅供研究", "结算", "成本", "方案", "代码", "信号日行业", "入场信号", "实际买入", "买价",
    "买入股数", "首次卖出信号", "卖出原因", "实际卖出", "卖价", "卖出股数", "自然月期限",
    "持有日历天", "持有交易日", "卖出拒单", "两侧佣金", "印花税", "过户费", "冲击",
    "现金红利", "红利补税", "净盈亏(元)", "成交额比", "同格差", "同行净差", "个股20日动量",
    "其余同行20日中位数", "共同池20日中位数",
)


class Market(NamedTuple):
    dates: list
    index: dict
    bars: dict
    actions: dict
    labels: dict
    halts: set


def inputs(con, symbols):
    dates = [str(d) for d in screen.calendar(con)]
    args = [symbols, dates[0], dates[-1]]
    bars = {}
    for s, d, op, close, amount in con.execute("""
        SELECT symbol,trade_date,open,close,amount FROM market.daily_bar
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
          AND security_type='stock' AND quality_status='trusted' AND adjust_type='none'
          AND NOT is_suspect AND is_suspended IS FALSE
    """, args).fetchall():
        k = s, str(d)
        if k in bars:
            raise ValueError("nonunique quote")
        bars[k] = (op, close, amount)
    actions, labels = defaultdict(list), defaultdict(list)
    for s, d, kind, cash, bonus, transfer in con.execute("""
        SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,transfer_share_ratio
        FROM market.corporate_action WHERE symbol IN (SELECT unnest(?))
            AND ex_date BETWEEN ? AND ? ORDER BY ALL
    """, args).fetchall():
        actions[s, str(d)].append((kind, cash or D(), (bonus or D())+(transfer or D())))
    for s, start, end, label in con.execute("""
        SELECT symbol,effective_from,effective_to,industry
        FROM lake.market.security_industry_history
        WHERE symbol IN (SELECT unnest(?)) ORDER BY ALL
    """, [symbols]).fetchall():
        labels[s].append((str(start), str(end or date.max), label.strip() if label else None))
    halts = {(s, str(d)) for s, d in con.execute("""
        SELECT symbol,trade_date FROM market.security_status_event
        WHERE symbol IN (SELECT unnest(?)) AND trade_date BETWEEN ? AND ?
        GROUP BY symbol,trade_date
        HAVING bool_and(coalesce(status='suspended' AND length(trim(source_name))>0
                                 AND batch_id>0, false))
    """, args).fetchall()}
    return Market(dates, {d: i for i, d in enumerate(dates)}, bars, actions, labels, halts)


def validate_entry(market, item):
    s, signal = item["symbol"], item["signal"]
    sector, strength, ratio, *_ = item["evidence"]
    if [v for a, b, v in market.labels[s] if a <= signal < b] != [sector]:
        raise ValueError("historical sector mismatch")
    i = market.index[signal]
    amounts = [market.bars[s, d][2] for d in market.dates[i-24:i+1]]
    if len(amounts) != 25 or min(amounts) <= 0:
        raise ValueError("incomplete close evidence")
    direct = 4*sum(amounts[-5:])/sum(amounts[:-5])
    if abs(direct-D(ratio)) > D("0.0000000001"):
        raise ValueError("amount window mismatch")
    # Multiply one-session adjustments directly. Do not use a current adjustment factor.
    multiplier = D(1)
    for k in range(i-19, i+1):
        events = market.actions.get((s, market.dates[k]), ())
        if events:
            if len(events) != 1 or events[0][0] not in ("cash_dividend", "bonus_share", "mixed"):
                raise ValueError("unreviewed adjustment at signal")
            _, cash, extra = events[0]
            prior = market.bars[s, market.dates[k-1]][1]
            multiplier *= (1+extra)*prior/(prior-cash)
    start = market.bars[s, market.dates[i-20]][1]
    momentum = multiplier*market.bars[s, signal][1]/start-1
    if abs(momentum-D(strength)) > D("0.0000000001"):
        raise ValueError("momentum window mismatch")


def audit(market, row, trades):
    if not check.pairs.valid(row) or row["name"] not in check.pairs.TRIALS:
        raise ValueError("expected one complete short path")
    trace = row["trace"]
    costs = check.tariff(row["fee"])
    rejects = Counter(
        (s, d) for _, d, s, n, *_ in trace["rejected"] if n < 0
    )
    holdings, flows, gross, tax = Counter(), Counter(), Counter(), Counter()
    completed = []
    for t in trades:
        validate_entry(market, t)
        s, start, end = t["symbol"], t["bought"], t["sold"]
        a, b = market.index[start], market.index[end]
        n, sold = t["quantity"], t["sold_quantity"]
        limit = check.deadline(date.fromisoformat(start))
        if (market.bars[s, start][0] != D(t["entry"]) or market.bars[s, end][0] != D(t["sale"])
                or str(limit) < end or b-a != t["sessions"]):
            raise ValueError("unreconciled dates or opening prices")
        asset, fees = run.venue.asset(s), Counter()
        for side, d, quantity in (("buy", start, n), ("sell", end, sold)):
            q = costs.quote(asset, date.fromisoformat(d), side, market.bars[s, d][0], quantity)
            flows[d] += q.cash_change
            fees.update({k: getattr(q, k) for k in run.book.ledger.FEES})
        dividends = basis = D()
        previous = None
        for d in market.dates[a:b]:
            events = market.actions.get((s, d), ())
            if events:
                if (d == start or len(events) != 1 or events[0][0] not in (
                    "cash_dividend", "bonus_share", "mixed",
                ) or (s, d) in market.halts):
                    raise ValueError("cannot independently settle this action")
                _, cash, addition = events[0]
                gross[d] += money(cash*n)
                dividends += money(cash*n)
                basis += cash*n
                n += int(n*addition)
            if (s, d) not in market.halts:
                previous = market.bars[s, d][1]
            if previous is None or previous <= 0:
                raise ValueError("missing previous mark")
            holdings[d] += previous*n
        withheld = money(basis*D("0.20"))
        tax[end] += withheld
        net = t["cash_ex_dividends"]+dividends-withheld
        if n != sold:
            raise ValueError("stock grant mismatch")
        count = sum(rejects[s, d] for d in market.dates[a:b])
        completed.append(dict(
            **t, fees=fees, gross=dividends, tax=withheld, net=net, retries=count, deadline=limit,
        ))
    cash = run.book.ledger.INITIAL
    for d, nav, liquid, stock, *_ in trace["daily"]:
        cash += flows[d]+gross[d]-tax[d]
        if cash != D(liquid) or holdings[d] != D(stock) or cash+holdings[d] != D(nav):
            raise ValueError(f"daily cash or stock mismatch {d}")
    if (sum(t["net"] for t in completed) != row["final"]-run.book.ledger.INITIAL
            or sum(t["retries"] for t in completed) != sum(rejects.values())
            or sum(t["gross"] for t in completed) != row["stock_gross"]
            or sum(t["tax"] for t in completed) != row["tax"]):
        raise ValueError("unallocated net profit or failed sale")
    return completed


def line(key, t):
    name, sup, fee, _ = key
    industry, strength, ratio, adjusted, shock, peers, market = t["evidence"]
    fees = t["fees"]
    if not industry or industry[0] in "=+-@":
        raise ValueError("unsafe sector label")
    return (
        "是", "补充" if sup else "严格", tables.SCENARIOS[fee], tables.LABELS[name],
        t["symbol"], industry, t["signal"], t["bought"], t["entry"], t["quantity"],
        t["exit_intent"], EXIT[t["reason"]], t["sold"], t["sale"], t["sold_quantity"],
        t["deadline"], t["days"], t["sessions"], t["retries"], fees["commission"],
        fees["stamp_duty"], fees["transfer_fee"], fees["impact"], t["gross"], t["tax"],
        t["net"], ratio, adjusted, shock, strength, peers, market,
    )


def reconcile(data, path, checksum):
    receipt, groups, rounds = check.load(path, checksum)
    if screen.sealed(data) != receipt["source"]:
        raise ValueError("unverified input archive")
    symbols = sorted({r["symbol"] for trades in rounds.values() for r in trades})
    with screen.connect(data) as con:
        market = inputs(con, symbols)
    output = {}
    for key, matched in sorted(rounds.items()):
        row = groups[0][key]
        if check.pairs.valid(row):
            output[key] = audit(market, row, matched)
    if screen.sealed(data) != receipt["source"]:
        raise ValueError("changed market")
    return output


def export(path, checksum):
    jobs = reconcile(Path("data").resolve(strict=True), path, checksum)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(HEAD)
    for key, trades in jobs.items():
        # Suppress duplicate cash ledgers in the convenient extract. Both are in the receipt.
        if key[1] and jobs.get((key[0], False, *key[2:])) == trades:
            continue
        for trade in trades:
            row = line(key, trade)
            if len(row) != len(HEAD):
                raise ValueError("incomplete trade row")
            writer.writerow(row)
    payload = buffer.getvalue().encode("utf-8-sig")
    target = run.FOLDER / path.name.replace("-accounts.json.gz", "-trades.csv")
    if path.parent != run.FOLDER or path == target or len(payload) > 3_000_000:
        raise ValueError("oversized or invalid trade export")
    with target.open("xb") as out:
        out.write(payload)
    if target.read_bytes() != payload:
        raise ValueError("trade readback failed")
    print(target, len(payload), sha256(payload).hexdigest(), sum(map(len, jobs.values())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    export(run.FOLDER / args.accounts, args.sha256)
