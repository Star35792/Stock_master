"""Post-replay peak, trough and recovery diagnostics from two frozen archives only."""

import gzip
import json
from collections import Counter
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path
from statistics import median

from app.backtest.cash_fees import research_costs
from app.market.cash_trading import CashInstrument
from scripts.ingest.industry_etf_contract import SYMBOLS
from scripts.research import (
    compare_mixed_pairs as compare,
    mixed_account_metrics as metrics,
    mixed_account_pairs as pairs,
)

VERSION = "mixed_breadth_drawdowns_v1"
BASE = (
    "20261228-1409-mixed-breadth.json.gz",
    "bf122b24b0bb436eb6f762d0899aa0c9b17494b36f592a4f231b37339899c757",
    "12a86a09d0a22c5c4fe439ef1739b1983995e8c849153387167e921b11bce380",
)
RIGHTS = (
    "20261228-1414-verified-breadth-rights.json.gz",
    "380efc7324f4329f841b289da31b83fd2ea102c513a1d4c42928bf4e6e1b98f2",
    "1d5252295fe847b7a039a4103fd72b3347f82bfb2c2a2867f6ac4f43902379b1",
)
NAMES = ("old", "inc_stocks", "inc_combo")
TARIFFS = tuple(research_costs(stress=s) for s in pairs.FLAGS)
KEYS = ("name", "interval", "offset", "supplemental", "stress", "first_signal")
FEES = ("commission", "stamp_duty", "transfer_fee", "handling_fee", "supervision_fee", "impact")
num, digest = pairs._number, compare._digest


def _load(directory, contract):
    name, compressed, body = contract
    data = (directory/name).read_bytes()
    if sha256(data).hexdigest() != compressed:
        raise ValueError("unexpected compressed archive")
    raw = gzip.decompress(data)
    if sha256(raw).hexdigest() != body:
        raise ValueError("unexpected archive body")
    return json.loads(raw)


def _read(directory):
    data, extra = (_load(directory, contract) for contract in (BASE, RIGHTS))
    compare._check(data, "inc_combo", "old", 60)
    days = [v[0] for v in data["rules"]["daily_counts"]]
    if (
        data["costs"] != [t.contract() for t in TARIFFS]
        or len(days) != 1440 or sorted(set(days)) != days
        or digest(days) != data["data"]["common_calendar"]
        or extra["source_sha256"] != BASE[2] or extra["rows_sha256"] != digest(extra["rows"])
        or extra["prior_batches_sha256"] != digest(data["batches"])
        or not extra["research_only"] or extra["pit_verified"]
        or extra["affected"] != len(extra["rows"]) or extra["affected"] != 359
    ):
        raise ValueError("unverified joint archive")
    return [data["continuous"], *data["windows"]], days, extra["rows"], data["names"]


def _key(row):
    return tuple(row[k] for k in KEYS)


def _scenario(rows, links, days):
    """Only an exact first strict failure can be substituted, in this one window."""
    index = {_key(row): row for row in rows}
    changes = {}
    for link in links:
        orig, outcome = link["original"], link["outcome"]
        ages = link["ages"]
        if not ages or sorted(set(ages)) != ages or len(ages) != len(link["verified_declines"]):
            raise ValueError("incomplete or repeated decline")
        if any(
            type(i) is not int or not 0 < i < outcome.get("completed_closes", len(days))
            or i >= len(days) or days[i] != item["day"]
            or item["kind"] != "verified_non_subscription"
            or type(item["held"]) is not int or item["held"] <= 0
            for i, item in zip(ages, link["verified_declines"], strict=True)
        ):
            raise ValueError("inconsistent non-subscription calendar")
        key = _key(orig)
        first = link["verified_declines"][0]
        day, symbol = first["day"], first["symbol"]
        if (
            key in changes or orig.get("supplemental") is not False
            or digest(index.get(key)) != digest(orig)
            or orig["blocked"] != f"unsupported held action for {symbol} on {day}"
            or ages[0] != orig["completed_closes"]
            or digest(_key(outcome)) != digest(key) or "trace" in outcome
            or "blocked" not in outcome and outcome["declined"] != len(ages)
            or any(num(v["cash_effect"]) or v["added"] for v in link["verified_declines"])
        ):
            raise ValueError("mismatched strict failure or non-subscription")
        changes[key] = outcome
    return [changes.get(_key(row), row) for row in rows]


def _dates(row, index):
    """Recovery of the worst drawdown differs from the last underwater spell."""
    peak, bottom, restored = (row[k] for k in ("peak_date", "trough_date", "recovery_date"))
    if num(row["drawdown"]) == 0:
        if any(d is not None for d in (peak, bottom, restored)):
            raise ValueError("flat path has a drawdown")
        return "no_drawdown"
    if (
        peak not in index or bottom not in index or index[peak] >= index[bottom]
        or restored is not None and (restored not in index or index[restored] <= index[bottom])
    ):
        raise ValueError("invalid peak, trough or recovery")
    return "unrecovered" if restored is None else "recovered"


def _summary(rows, index):
    """All input records here are complete. Durations count close-to-close intervals."""
    values = {}
    dates = Counter(_dates(r, index) for r in rows)
    for field in (
        "total", "drawdown", "stock_pnl", "fund_pnl", "stock_exposure", "fund_exposure",
        "friction", "tax", "pending_tax",
    ):
        values[field] = median(num(r[field]) for r in rows) if rows else None
    for r in rows:
        final = num(r["final"])
        if (
            r["observations"] != len(index) or final != (1+num(r["total"]))*50000
            or final-50000 != num(r["stock_pnl"])+num(r["fund_pnl"])
            or sum(num(r["fees"][k]) for k in FEES) != num(r["friction"])
        ):
            raise ValueError("incomplete or unbalanced outcome")

    def months(key):
        return dict(sorted(Counter(r[key][:7] for r in rows if r[key]).items()))

    recovered = [
        index[r["recovery_date"]]-index[r["trough_date"]] for r in rows if r["recovery_date"]
    ]
    censored = [
        len(index)-1-index[r["trough_date"]] for r in rows
        if r["trough_date"] and not r["recovery_date"]
    ]
    return dict(
        completed=len(rows), medians=values,
        worst=min((num(r["drawdown"]) for r in rows), default=None),
        peak_months=months("peak_date"), trough_months=months("trough_date"),
        recovered=dates["recovered"], unrecovered=dates["unrecovered"],
        no_drawdown=dates["no_drawdown"],
        median_recovery_sessions=median(map(D, recovered)) if recovered else None,
        median_censored_sessions=median(map(D, censored)) if censored else None,
    )


def _contrast(left, right):
    """Compare identical offsets. Medians of components need not sum to a median net change."""
    if list(left) != list(right):
        raise ValueError("different comparison offsets")
    changes = {}
    for field in ("total", "drawdown", "stock_pnl", "fund_pnl", "friction", "tax"):
        changes[field] = [num(left[k][field])-num(right[k][field]) for k in left]
    wins = [
        k for k, gain, dd in zip(left, changes["total"], changes["drawdown"], strict=True)
        if gain > 0 and dd > 0
    ]
    return dict(
        paired=len(left), double_offsets=wins,
        sum_net_change={
            k: sum(changes[k], D()) if left else None for k in ("stock_pnl", "fund_pnl")
        },
        median_delta={k: median(v) if v else None for k, v in changes.items()},
    )


def _cohort(rows, days, interval):
    index = {d: i for i, d in enumerate(days)}
    active = [r for r in rows if (
        r["name"] in NAMES and r["interval"] == interval and not r["supplemental"]
    )]
    if len(active) != len(NAMES)*2*len(pairs.OFFSETS):
        raise ValueError("unexpected account grid")
    by_group = {}
    common = set(pairs.OFFSETS)
    for stress in pairs.FLAGS:
        for name in NAMES:
            members = {
                r["offset"]: r for r in active if r["stress"] is stress and r["name"] == name
            }
            if members.keys() != set(pairs.OFFSETS):
                raise ValueError("missing portfolio starts")
            complete = {i: r for i, r in members.items() if "blocked" not in r}
            common.intersection_update(complete)
            by_group[name, stress] = (members, complete)
    layers = []
    for stress in pairs.FLAGS:
        outputs, matched = {}, {}
        for name in NAMES:
            members, complete = by_group[name, stress]
            matched[name] = {i: complete[i] for i in sorted(common)}
            outputs[name] = dict(
                blocked=dict(Counter(r["blocked"] for r in members.values() if "blocked" in r)),
                all_completed=_summary(list(complete.values()), index),
                common=_summary(list(matched[name].values()), index),
            )
        comparisons = {
            a+"_minus_"+b: _contrast(matched[a], matched[b])
            for i, a in enumerate(NAMES) for b in NAMES[:i]
        }
        layers.append(dict(stress=stress, groups=outputs, comparisons=comparisons))
    return dict(
        interval=interval, planned=len(pairs.OFFSETS), common_offsets=sorted(common), layers=layers,
    )


def _trade_flows(row, days, balances):
    flows = {d: Counter() for d in days}
    fees = Counter()
    index = {d: i for i, d in enumerate(days)}
    available, last, seen = D(), 0, set()
    for signal, d, s, n, limit, price, charge, debit, after, _, _retry in row["trace"]["fills"]:
        i = index[d]
        if (
            not i or i < last or days[i-1] != signal or (s, d) in seen
            or type(n) is not int or not n
        ):
            raise ValueError("unordered, duplicate or non-adjacent trade")
        if i != last:
            available = balances[days[i-1]][1]
            last = i
        seen.add((s, d))
        asset = CashInstrument(s, "domestic_equity_etf" if s in SYMBOLS else "stock", BASE[2])
        side = "buy" if n > 0 else "sell"
        cost = TARIFFS[row["stress"]].quote(asset, date.fromisoformat(d), side, num(price), abs(n))
        available += cost.cash_change
        if (
            not asset.valid_price(num(limit)) or (cost.fill_price-num(limit))*n > 0
            or cost.total_cost != num(charge) or cost.cash_change != num(debit)
            or available != num(after) or available < 0
        ):
            raise ValueError("unbalanced trade or fees")
        kind = "fund" if s in SYMBOLS else "stock"
        flows[d][kind+"_cash"] += cost.cash_change
        flows[d][kind+"_friction"] += cost.total_cost
        for k in FEES:
            fees[k] += getattr(cost, k)
    if len(seen) != row["trades"] or any(fees[k] != num(row["fees"][k]) for k in FEES):
        raise ValueError("unreconciled executions or transaction costs")
    return flows


def _claims(report, days, balances, flows):
    # The fund ledger stores only two examples per event type. Never extrapolate.
    events = [v for v in report["examples"] if v["kind"] == "cash_dividend"]
    if len(events) != report["cash_events"]:
        raise ValueError("incomplete fund cash evidence")
    seen = set()
    for e in events:
        ex, pay = e["ex"], e["payment_due"]
        key = e["symbol"], ex
        if (
            key in seen or key[0] not in SYMBOLS or e["record"] not in balances
            or ex not in balances or not e["record"] < ex <= pay or num(e["amount"]) <= 0
            or pay <= days[-1] and pay not in balances
        ):
            raise ValueError("invalid fund entitlement")
        seen.add(key)
        flows[ex]["fund_dividend"] += num(e["amount"])
        if pay in balances:
            flows[pay]["fund_paid"] += num(e["amount"])
    # The stock ledger keeps halted claims inside the frozen mark, with zero receivable.
    # Never assign a cash residual to stocks if ANY daily claim cannot be traced to an ETF.
    due = paid = D()
    for d in days:
        due += flows[d]["fund_dividend"]-flows[d]["fund_paid"]
        paid += flows[d]["fund_paid"]
        if due != balances[d][4]:
            raise ValueError("unexplained receivable")
    if due != num(report["receivable"]) or paid != num(report["cash_paid"]):
        raise ValueError("fund payments or terminal claim differ")


def _leg(start, end, balances, flows):
    """Use (start, end]. Fill cash already includes friction. Income accrues once on ex day."""
    opening, closing = balances[start], balances[end]
    totals = Counter()
    n = 0
    for d, values in flows.items():
        if start < d <= end:
            totals.update(values)
            n += 1
    cash = closing[1]-opening[1]
    stock_income = cash-totals["stock_cash"]-totals["fund_cash"]-totals["fund_paid"]
    stock = closing[2]-opening[2]+totals["stock_cash"]+stock_income
    fund = closing[3]-opening[3]+totals["fund_cash"]+totals["fund_dividend"]
    if stock+fund != closing[0]-opening[0]:
        raise ValueError("unreconciled interval net changes")
    return dict(
        start=start, end=end, sessions=n, initial=opening[0], final=closing[0],
        net=stock+fund, stock_pnl=stock, fund_pnl=fund, stock_net_cash_income=stock_income,
        fund_dividend=totals["fund_dividend"], stock_friction=totals["stock_friction"],
        fund_friction=totals["fund_friction"],
    )


def _episode(row, days):
    t = row["trace"]
    daily, stock, fund = t["daily"], t["stock"], t["fund"]
    if (
        row["offset"] or row["stress"] or [line[0] for line in daily] != days
        or digest([line[1] for line in daily]) != row["equity_sha256"]
        or digest(t["fills"]) != row["fills_sha256"] or digest(stock) != row["stock_actions"]
        or digest(fund) != row["fund_actions"] or num(stock["receivable"])
    ):
        raise ValueError("unverified daily evidence")
    balances = {}
    for d, *values in daily:
        net, cash, shares, units, due = balances[d] = tuple(map(num, values))
        if min(cash, shares, units, due) < 0 or net != cash+shares+units+due:
            raise ValueError("unbalanced close")
    records = metrics.summarize(
        [date.fromisoformat(d) for d in days], [v[0] for v in balances.values()],
        [v[2]+v[3] for v in balances.values()],
    )
    if (
        balances[days[0]][1] != 50000 or balances[days[-1]][1] != num(row["cash"])
        or any(str(records[k]) != str(row[k]) for k in (
            "peak_date", "trough_date", "recovery_date", "drawdown", "final",
        ))
    ):
        raise ValueError("incorrect account or drawdown dates")
    flows = _trade_flows(row, days, balances)
    _claims(fund, days, balances, flows)
    full = _leg(days[0], days[-1], balances, flows)
    if (
        any(full[k] != num(row[k]) for k in ("stock_pnl", "fund_pnl"))
        or full["stock_friction"]+full["fund_friction"] != num(row["friction"])
        or full["stock_net_cash_income"] != num(stock["net_cash"])
        or num(stock["net_cash"]) != num(row["stock_gross"])-num(row["tax"])
        or num(stock["tax_debited"]) != num(row["tax"])
        or num(stock["cash_paid"]) != num(row["stock_gross"])
        or num(stock["tax"]["pending_tax"]) != num(row["pending_tax"])
        or num(fund["cash_paid"]) != num(row["fund_paid"])
    ):
        raise ValueError("unreconciled stock or fund attribution")
    top, bottom, recovery = (row[k] for k in ("peak_date", "trough_date", "recovery_date"))
    return dict(
        **{k: row[k] for k in KEYS}, drawdown=row["drawdown"], recovery_date=recovery,
        full=full, full_paid_tax=row["tax"], pending_tax=row["pending_tax"],
        fall=_leg(top, bottom, balances, flows) if top else None,
        rebound=_leg(bottom, recovery or days[-1], balances, flows) if bottom else None,
        status=_dates(row, {d: i for i, d in enumerate(days)}),
    )


def _window(w, window, days, links, names):
    rows = window["accounts"]
    if (
        window["calendar_sha256"] != digest(days) or window["sessions"] != len(days)
        or window["start"] != days[0] or window["end"] != days[-1]
        or any(r["first_signal"] != days[r["offset"]] for r in rows)
    ):
        raise ValueError("inconsistent trading dates or offsets")
    pairs._grid(rows, names)
    derived = _scenario(rows, links, days)
    pairs._grid(derived, names)
    episodes = [
        _episode(row, days) for row in rows if row["name"] in NAMES and "trace" in row
    ]
    return dict(
        window=w, start=days[0], end=days[-1], contains_2022=any(d[:4] == "2022" for d in days),
        changed=sum(item["original"]["name"] in NAMES for item in links),
        strict=[_cohort(rows, days, f) for f in pairs.INTERVALS],
        non_subscription=[_cohort(derived, days, f) for f in pairs.INTERVALS],
        original_episodes=episodes,
    )


def run(directory=Path("data/backtests")):
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        windows, days, links, names = _read(Path(directory))
        calendars = [days, *(days[i:i+240] for i in range(0, len(days), 240))]
        results = [
            _window(w, source, calendar, [r for r in links if r["window"] == w], names)
            for w, (source, calendar) in enumerate(zip(windows, calendars, strict=True))
        ]
        if (
            [len(r["original_episodes"]) for r in results] != [7, 0, 0, 0, 0, 0, 12]
            or any(type(r["window"]) is not int or r["window"] not in range(7) for r in links)
        ):
            raise ValueError("unexpected daily evidence coverage")
        return dict(
            version=VERSION, research_only=True, ex_post=True, automatic_promotion=False,
            pit_verified=False, tradability_verified=False, survivorship_bias_resolved=False,
            sources=[BASE, RIGHTS], names=NAMES, without_2022_resets=[
                r["window"] for r in results if not r["contains_2022"]
            ],
            scope=dict(
                common="same window, interval and settlement, all three names and both fees",
                units="signed ratios and CNY, sums across paired paths are not portfolio returns",
                cash_income="settled stock dividends net of sale withholding, not gross accruals",
                original_episodes="offset zero, base fees only, original settlement as labelled",
                intervals="start close excluded, end close included, no new orders simulated",
                costs="net changes include all friction and settled taxes",
                taxes_by_interval=None, industry=None, individual_stock_marks=None,
                unavailable="no dated sector, position values or complete withholding journal",
                unrecovered="rebound ends at the last close if the previous high is not regained",
                without_2022="independent cash starts, no stitching or synthetic drawdowns",
            ),
            windows=results,
        )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
