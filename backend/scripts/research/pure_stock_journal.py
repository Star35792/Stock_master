"""Read-only signal and execution checks for authenticated pure-stock account results.

Post-sale returns use adjusted close observations, never the fill or a counterfactual
trade. The archive contains successful entries for all accounts, but only traced
accounts identify rejected purchases. Reinvestment refers to the first filled batch.
"""

from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal as D, DecimalException, localcontext
from fractions import Fraction
from itertools import product
from statistics import median

from scripts.research import (
    compare_mixed_costs as costs,
    compare_pure_stock as report,
    mixed_account_pairs as pairs,
    mixed_cash_account as ledger,
    mixed_cash_orders as orders,
    pure_stock_selection as selection,
    pure_stock_signals as signals,
)

VERSION = "pure_stock_journal_v1"
_REJECT = {
    "action_or_halt", "outside_listing", "suspended", "unknown_status", "missing_band",
    "not_sellable", "split_odd_lot", "no_trusted_open", "missing_or_off_tick",
    "inconsistent_band", "limit_outside_band", "limit_down", "below_limit",
}
_FILLED = {
    prefix + kind for prefix in ("", "provisional_", "checked_")
    for kind in ("stored_unverified", "inferred_pre_close", "inferred_ex_date")
}
_COUNTS = (
    "signals", "orders", "retries", "rejects", "deferred", "fills", "pending", "unresolved",
    "never_sent", "target_bought", "other_bought", "not_bought", "intervening_exit",
)
_number = pairs._number
_count = report._count


def _require(test, message):
    if not test:
        raise ValueError(message)


class _Period:
    def __init__(self, days, menus):
        self.days = tuple(days)
        self.index = {str(day): i for i, day in enumerate(days)}
        self.closes = tuple(menus[day].close for day in days)
        self.last = len(days) - 1
        self.triggers = {}

    def at(self, stamp):
        if not isinstance(stamp, str) or stamp not in self.index:
            raise ValueError("event outside account window")
        return self.index[stamp]

    def first(self, s, rule, start):
        """First mandatory sale after a fill. Never carry an event across window boundaries."""
        if rule == "hold":
            return None
        mode = "cut" if rule.startswith("cut") else rule
        key = s, mode
        if key not in self.triggers:
            triggered = []
            for i, close in enumerate(self.closes):
                if mode == "cut":
                    watch = close.watch.get(s)
                    cash = watch.annual_cash if watch else None
                    hit = cash is not None and cash[2] < min(cash[:2])
                else:
                    short, long = close.trends.get(s, (None, None))
                    hit = long is not None and long < 0 and (
                        mode == "slow" or short is not None and short < 0
                    )
                if hit:
                    triggered.append(i)
            self.triggers[key] = triggered
        dates = self.triggers[key]
        k = bisect_left(dates, start)
        return dates[k] if k < len(dates) else None


def _cash(watch):
    cash = watch.annual_cash if watch else None
    _require(
        cash is not None and len(cash) == 3 and all(_number(d) > 0 for d in cash),
        "missing annual cash evidence",
    )
    return cash


def _price(watch):
    cash = _cash(watch)
    price = Fraction(min(cash[-1], sorted(cash)[1])) / watch.conservative
    cents = price * 100
    _require(cents.denominator == 1 and price > 0, "unreconciled conservative yield")
    return D(cents.numerator) / 100


def _replacement(row, close, day, symbol, proof, held):
    target = proof["candidate"]
    old, new = close.watch[symbol], close.watch[target]
    a, b = _cash(old), _cash(new)
    y, peer, other = old.conservative, old.peer_yield, new.conservative
    _require(
        len(held) == orders.SEATS and target not in held
        and a[-1] >= min(a[:2]) and b[-1] >= min(b[:2])
        and old.industry == new.industry == proof["industry"]
        and any(p.symbol == target and p.industry == old.industry for p in close["value"])
        and None not in (y, peer, other, new.peer_yield)
        and 0 < y <= peer and other > max(y, new.peer_yield)
        and (proof["old_y"], proof["peer_y"], proof["new_y"]) == tuple(map(str, (y, peer, other))),
        "unverified replacement opportunity",
    )
    old_px, new_px = _price(old), _price(new)
    value, purchase, principal, tax = (
        _number(proof[k]) for k in ("old_value", "new_value", "principal", "latent_tax")
    )
    size = Fraction(value) / Fraction(old_px)
    n = proof["quantity"]
    _require(
        size.denominator == 1 and size >= held[symbol][1]
        and (row["grants"] or size == held[symbol][1])
        and type(n) is int and 0 < n <= orders.MAX_ORDER and n % orders.LOT == 0
        and purchase == n * new_px and 0 < principal <= min(purchase, value)
        and tax >= 0 and tax == tax.quantize(D(".01")), "invalid replacement quantity or tax",
    )
    sale = orders.quote(
        row["stress"], symbol, day, "sell", old_px, size.numerator, tariffs=orders.HUAXIN,
    )
    buy = orders.quote(row["stress"], target, day, "buy", new_px, n, tariffs=orders.HUAXIN)
    if row["name"] == "exit_full":
        _require(principal <= sale.cash_change - tax, "unfunded full replacement")
        gain = Fraction(purchase) * other - Fraction(value) * y
    else:
        gain = Fraction(principal) * (other - y)
    _require(
        set(proof) == {
            "old_y", "peer_y", "new_y", "candidate", "industry", "quantity", "principal",
            "old_value", "new_value", "incremental", "sale_cost", "buy_cost", "latent_tax",
        }
        and proof["incremental"] == str(gain)
        and _number(proof["sale_cost"]) == sale.total_cost
        and _number(proof["buy_cost"]) == buy.total_cost
        and gain > Fraction(buy.total_cost + sale.total_cost + tax),
        "unverified replacement costs or incremental cash",
    )


def _evidence(row, period, held, event, i, rule):
    s, reason, proof = event["symbol"], event["reason"], event["evidence"]
    close = period.closes[i]
    due = period.first(s, rule, held[s][0])
    if reason == "replace":
        _require(
            rule in ("cut_or_replace", "cut_or_reinvest") and (due is None or i < due),
            "unexpected replacement or overdue cut",
        )
        _replacement(row, close, period.days[i], s, proof, held)
    elif reason == "cut":
        actual = _cash(close.watch[s])
        _require(
            rule.startswith("cut") and i == due and proof == {"annual_cash": list(map(str, actual))}
            and actual[2] < min(actual[:2]), "unverified dividend cut",
        )
    elif reason in ("break", "slow"):
        short, long = close.trends[s]
        _require(
            rule == reason and i == due and long is not None and long < 0
            and (reason == "slow" or short is not None and short < 0)
            and proof == dict(m20=None if short is None else str(short), m60=str(long)),
            "unverified trend break",
        )
    else:
        raise ValueError("unknown exit reason")


def _attempts(event, period, counts, rejected):
    """Every close from the first signal to sale or sample end must be accounted for."""
    _require(
        set(event) == {"symbol", "signal", "reason", "evidence", "orders", "deferred", "filled"},
        "malformed exit event",
    )
    s, start = event["symbol"], period.at(event["signal"])
    attempts, deferred, fill = event["orders"], event["deferred"], event["filled"]
    _require(type(attempts) is list and type(deferred) is list, "invalid attempt journal")
    stop = period.last + 1 if fill is None else period.at(fill[0])
    delayed = [period.at(d) for d in deferred]
    sent = [period.at(a[0]) for a in attempts]
    _require(
        start < stop and delayed == sorted(delayed) and sent == sorted(sent)
        and sorted(delayed + sent) == list(range(start, stop)), "gap or duplicate in exit attempts",
    )
    counts.update(
        signals=1, orders=len(sent), retries=max(0, len(sent) - 1), deferred=len(delayed),
        never_sent=int(not sent), unresolved=int(fill is None),
    )
    execution = None
    for i, (signal, n, limit, opened, source) in zip(sent, attempts, strict=True):
        floor = _number(limit)
        _require(
            type(n) is int and n < 0 and orders.asset(s).valid_price(floor),
            "unsigned sell or invalid limit",
        )
        if i == period.last:
            _require(opened is None and source is None and fill is None, "invalid pending order")
            counts["pending"] += 1
        elif period.at(opened) != i + 1:
            raise ValueError("sell was not attempted at next open")
        elif fill is not None and i + 1 == stop:
            _require(
                type(fill) is list and len(fill) == 2 and source in _FILLED
                and _number(fill[1]) >= floor, "invalid sale execution",
            )
            execution = (signal, opened, s, n, limit, fill[1])
            counts["fills"] += 1
        else:
            _require(source in _REJECT, "unknown rejection or omitted execution")
            rejected[source] += 1
            counts["rejects"] += 1
    _require((execution is None) == (fill is None), "fill without a matching order")
    return execution


def _reinvest(events, entries, period, counts):
    """Only the first post-sale filled batch, with no intervening exit instruction."""
    entry_signals = [period.at(e[0]) for e in entries]
    for k, event in enumerate(events):
        if event["reason"] != "replace" or event["filled"] is None:
            continue
        day = period.at(event["filled"][0])
        j = bisect_left(entry_signals, day)
        stop = period.at(events[k + 1]["signal"]) if k + 1 < len(events) else None
        if stop is not None and (j == len(entries) or stop <= entry_signals[j]):
            counts["intervening_exit"] += 1
            counts["not_bought"] += 1
        elif j == len(entries):
            counts["not_bought"] += 1
        else:
            batch = set()
            first = entry_signals[j]
            while j < len(entries) and entry_signals[j] == first:
                batch.add(entries[j][2])
                j += 1
            key = "target_bought" if event["evidence"]["candidate"] in batch else "other_bought"
            counts[key] += 1


def _fees(row, period, fills):
    _require(
        len(fills) == row["trades"] == _count(row["audit"], "stock_trades")
        and costs.execution_sha256(fills) == row["execution_sha256"],
        "execution ledger changed",
    )
    fees = dict.fromkeys(ledger.FEES, D())
    for _, stamp, s, n, _, price in fills:
        # Quantities are signed in the execution hash and absolute in the fee contract.
        q = orders.quote(
            row["stress"], s, period.days[period.at(stamp)], "buy" if n > 0 else "sell",
            _number(price), abs(n), tariffs=orders.HUAXIN,
        )
        for key in fees:
            fees[key] += getattr(q, key)
    _require(
        all(_number(row["fees"][k]) == v for k, v in fees.items())
        and sum(fees.values()) == _number(row["friction"]), "execution fees changed",
    )
    if "trace" in row:
        trace = row["trace"]
        _require(
            costs.execution_sha256(trace["fills"]) == row["execution_sha256"]
            and costs.digest(trace["fills"]) == row["fills_sha256"],
            "trace and journal disagree",
        )
        attempts = {
            (a[0], event["symbol"]): [a[1], a[2], a[3], a[4]]
            for event in row["journal"]["exits"] for a in event["orders"] if a[3] is not None
        }
        actual = {
            (signal, s): [n, limit, day, source]
            for signal, day, s, n, limit, _, source in trace["rejected"] if n < 0
        }
        actual.update({
            (signal, s): [n, limit, day, source]
            for signal, day, s, n, limit, _, _, _, _, source, _ in trace["fills"] if n < 0
        })
        _require(attempts == actual, "sale trace changed")


def _ownership(row, period, entries, events, sales):
    queue, daily, rule = signals.POLICIES[row["name"]]
    starts, buys, sells = (defaultdict(list) for _ in range(3))
    previous = -1
    for signal, stamp, s, n, _ in entries:
        i = period.at(signal)
        _require(
            row["offset"] <= i and previous <= i and period.at(stamp) == i + 1
            and (daily or (i - row["offset"]) % row["interval"] == 0)
            and type(n) is int and n > 0 and n % orders.LOT == 0
            and any(p.symbol == s for p in period.closes[i][queue]), "unverified entry",
        )
        previous = i
        buys[i + 1].append((s, n))
    previous = -1
    for event in events:
        i = period.at(event["signal"])
        _require(row["offset"] <= i and previous <= i, "misordered exit journal")
        previous = i
        starts[i].append(event)
    for _, day, s, n, _, _ in sales:
        sells[period.at(day)].append((s, n))
    held, live = {}, set()
    for i in sorted(starts.keys() | buys.keys() | sells.keys()):
        _require(
            len(held) + len(buys[i]) <= orders.SEATS
            and not any(s in held for s, _ in buys[i]),
            "purchase anticipated a sale or added shares",
        )
        for s, n in sells[i]:
            _require(s in live and s in held and n < 0, "unowned or unrequested sale")
            live.remove(s)
            held.pop(s)
        for s, n in buys[i]:
            _require(s not in held, "duplicate holding")
            held[s] = i, n
        for event in starts[i]:
            s = event["symbol"]
            _require(s in held and s not in live, "exit while absent or already selling")
            if event["reason"] == "replace":
                _require(not live and len(starts[i]) == 1, "concurrent replacement")
            _evidence(row, period, held, event, i, rule)
            size = held[s][1]
            for _, n, *_ in event["orders"]:
                _require(-n >= size and (row["grants"] or -n == size), "partial or inflated sale")
                size = -n
            live.add(s)
    for s, (i, _) in held.items():
        _require(s in live or period.first(s, rule, i) is None, "missing required sale")
    if not row["grants"]:
        _require(
            costs.holdings_sha256({s: n for s, (_, n) in held.items()}) == row["holdings_sha256"],
            "terminal stock inventory changed",
        )


def _account(row, period, *, disclosure=None):
    """Return only per-reason counts and actual sale keys, excluding rejected orders."""
    name, a = row["name"], row["audit"]
    journal = row["journal"]
    entries, events = journal["entries"], journal["exits"]
    fields = {"entries", "exits"} if disclosure is None else {"entries", "exits", "buy_signals"}
    _require(
        set(journal) == fields and type(entries) is list and type(events) is list,
        "invalid account journal",
    )
    _require("grants" in row and _count(row, "grants") >= 0, "missing share grant count")
    counts, rejected, sold = defaultdict(Counter), Counter(), defaultdict(set)
    sales, off_cycle = [], 0
    for event in events:
        reason = event["reason"]
        execution = _attempts(event, period, counts[reason], rejected)
        off_cycle += (period.at(event["signal"]) - row["offset"]) % row["interval"] != 0
        if execution:
            sales.append(execution)
            sold[reason].add((period.at(execution[1]), execution[2]))
    if disclosure is None:
        _ownership(row, period, entries, events, sales)
    else:
        disclosure(row, period, entries, events, sales, rejected)
    fills = [(d, day, s, n, None, px) for d, day, s, n, px in entries]
    _fees(row, period, fills + sales)
    if "replace" in counts:
        _reinvest(events, entries, period, counts["replace"])
    total = sum(counts.values(), Counter())
    checkpoints = len(period.days[row["offset"]::row["interval"]])
    sessions = len(period.days) - row["offset"]
    daily = disclosure is not None or signals.POLICIES[name][1]
    expected = {
        "decisions": checkpoints, "off_cycle_exits": off_cycle, "signal_closes": sessions,
        "entry_closes": sessions if daily else checkpoints,
        "second_orders": 0, "fund_trades": 0,
    }
    for k in ("signals", "orders", "deferred", "fills", "rejects", "pending", "unresolved"):
        expected["exit_" + k] = total[k]
    for reason in ("cut", "slow", "break", "replace", "deterioration"):
        expected[f"exit_{reason}_signals"] = counts.get(reason, {}).get("signals", 0)
    all_rejects = sum(_count(a, k) for k in a if k.startswith("reject_"))
    _require(
        all(_count(a, k) == v for k, v in expected.items())
        and all(_count(a, "reject_" + k) >= v for k, v in rejected.items())
        and _count(a, "cannot_sell") + _count(a, "sale_fee_unfunded") == total["deferred"]
        and total["signals"] == total["fills"] + total["unresolved"]
        and total["orders"] == total["fills"] + total["rejects"] + total["pending"]
        and total["pending"] <= _count(row, "pending")
        and _count(a, "orders") == len(fills) + len(sales) + all_rejects + row["pending"],
        "signal, order or pending totals differ",
    )
    return counts, rejected, sold


def _after(period, sold):
    """Measure the same stock between closes, with each trading date and symbol used once."""
    output = {}
    for pos, horizon in enumerate((20, 60)):
        observed, short, missing = [], 0, 0
        for i, s in sorted(sold):
            if i + horizon > period.last:
                short += 1
                continue
            value = period.closes[i + horizon].trends[s][pos]
            if value is None:
                missing += 1
            else:
                observed.append(_number(value))
        down = sum(v < 0 for v in observed)
        output[str(horizon)] = dict(
            unique_sales=len(sold), observed=len(observed), unknown=missing, too_late=short,
            median=median(observed) if observed else None, down=down,
            down_share=D(down) / len(observed) if observed else None,
        )
    return output


def _economic(row):
    # The two daily clocks differ only in checkpoint labels and their two counters.
    result = {k: v for k, v in row.items() if k not in {"interval", "audit"}}
    if "audit" in row:
        result["audit"] = {
            k: v for k, v in row["audit"].items() if k not in {"decisions", "off_cycle_exits"}
        }
    return result


def _layer(period, rows, supplemental, stress):
    reasons, rejected, sold = defaultdict(Counter), Counter(), defaultdict(set)
    complete, blocked, unsent = [], Counter(), Counter()
    for row, checked in rows:
        if checked is None:
            blocked[row["blocked"]] += 1
            continue
        complete.append(row["offset"])
        counts, rejections, keys = checked
        for reason, values in counts.items():
            reasons[reason].update(values)
            sold[reason].update(keys[reason])
        rejected.update(rejections)
        for key in ("cannot_sell", "sale_fee_unfunded"):
            unsent[key] += _count(row["audit"], key)

    def details(counts, keys):
        return dict(**{k: counts[k] for k in _COUNTS}, after=_after(period, keys))

    all_sales = set().union(*sold.values())
    return dict(
        supplemental=supplemental, stress=stress, complete=len(complete), offsets=complete,
        blocked=blocked.total(), blocked_reasons=dict(blocked),
        rejections=dict(rejected), unsent=dict(unsent),
        total=details(sum(reasons.values(), Counter()), all_sales),
        by_reason={reason: details(totals, sold[reason]) for reason, totals in reasons.items()},
    )


def _window(
    window, period, names, active, continuous, *, account=_account, layer=_layer, daily=None,
):
    days = period.days
    _require(
        window["calendar_sha256"] == costs.digest(list(map(str, days)))
        and window["sessions"] == len(days) and window["start"] == str(days[0])
        and window["end"] == str(days[-1]), "misaligned journal calendar",
    )
    pairs._grid(window["accounts"], names)
    rows, summary, layers = {}, {}, {}
    for row in window["accounts"]:
        name = row["name"]
        if name not in active:
            continue
        key = name, row["interval"], row["supplemental"], row["stress"], row["offset"]
        _require(row["first_signal"] == str(days[row["offset"]]), "start shifted across windows")
        report._values(row, (days[-1] - days[0]).days)
        if "blocked" in row:
            _require(
                not {"journal", "audit", "execution_sha256", "trace"} & row.keys()
                and 0 <= _count(row, "completed_closes") <= len(days)
                and "completed_closes" in row, "interrupted account with execution journal",
            )
            checked = None
        else:
            checked = account(row, period)
        rows[key] = row, checked
    for name in active:
        complete = sum(n == name and r[1] is not None for (n, *_), r in rows.items())
        summary[name] = dict(
            complete=complete, blocked=len(pairs.OFFSETS) * 8 - complete,
            daily_pairs=0, identical_interruptions=0,
        )
        if continuous:
            layers[name] = []
        for supplemental, stress in product((False, True), repeat=2):
            arm = []
            for offset in pairs.OFFSETS:
                key = supplemental, stress, offset
                right = rows[name, 60, *key]
                if (signals.POLICIES[name][1] if daily is None else name in daily):
                    left = rows[name, 20, *key]
                    _require(
                        _economic(left[0]) == _economic(right[0]), "daily economic paths diverged",
                    )
                    count = "identical_interruptions" if right[1] is None else "daily_pairs"
                    summary[name][count] += 1
                arm.append(right)
            if continuous:
                layers[name].append(layer(period, arm, supplemental, stress))
    return dict(start=str(days[0]), end=str(days[-1]), sessions=len(days), groups=summary), layers


def audit(result, menus):
    """Check every complete account, report outcomes for the continuous 60-session arm."""
    try:
        report._contract(result)
        names = result["names"]
        active = tuple(name for name in signals.POLICIES if name in names)
        _require(active, "missing signal strategies")
        report.paired._check(result, active[0], report.BASE, 60, schedule="huaxin")
        days = tuple(menus)
        windows = [result["continuous"], *result["windows"]]
        _require(
            len(days) == 1440 and all(type(d) is date and menus[d].day == d for d in days)
            and list(days) == sorted(set(days)), "missing or unordered close menus",
        )
        panel = selection.evidence(days, {d: menus[d].close for d in days})
        _require(
            selection.digest(panel) == result["rules"]["panel_sha256"],
            "journal evidence differs from replay panel",
        )
        report._check_scenario(windows, result.get("non_subscription"))
        spans, groups = [], {}
        with localcontext(Context(prec=56)):
            for i, window in enumerate(windows):
                subset = days if not i else days[(i - 1) * 240:i * 240]
                record, layers = _window(window, _Period(subset, menus), names, active, not i)
                spans.append(record)
                if not i:
                    groups = layers
        return dict(
            version=VERSION, plan=signals.PLAN, reinvestment_plan=signals.REINVESTMENT,
            research_only=True, ex_post=True, automatic_promotion=False, pit_verified=False,
            interval=60, non_subscription="non_subscription" in result,
            panel_sha256=result["rules"]["panel_sha256"], continuous=spans[0],
            windows=spans[1:], groups=groups,
            reinvestment_basis="first_filled_batch_after_sale_before_next_exit_signal",
            after_basis="unique_symbol_and_sale_day_adjusted_close_not_opening_fill",
        )
    except (KeyError, IndexError, TypeError, AttributeError, DecimalException, ZeroDivisionError):
        raise ValueError("missing or malformed pure-stock journal evidence") from None
