"""Offline D journal checks on the original or separately authenticated rights scenario."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Context, Decimal as D, DecimalException, localcontext

from scripts.research import (
    disclosed_stock_journal as disclosure,
    pure_stock_journal as base,
    replay_pure_peer as r,
)

VERSION = "pure_peer_journal_v1"
p, orders = r.policy, base.orders
require, number = base._require, base._number
_REPLACED = ("pending", "rejected", "filled", "deferred")
_STOPPED = ("insufficient", "not_permitted", "new_action", "industry_changed", "left_queue")


def _buys(period, by_day, at_sale):
    """Rank is the ordinal among submitted intentions, in B order with gaps allowed."""
    for i, signals in by_day.items():
        queue = [item.symbol for item in period.closes[i]["income"]]
        previous = -1
        for rank, item in enumerate(signals, 1):
            symbol, status, target = item["symbol"], item["status"], item["target"]
            fields = {"signal", "symbol", "target", "rank", "replacement", "status"}
            require(
                type(item["rank"]) is int and rank == item["rank"]
                and symbol in queue and queue.index(symbol) > previous
                and item["replacement"] is (i in at_sale)
                and type(target) is int and 0 < target <= orders.MAX_ORDER
                and target % orders.LOT == 0 and status in _REPLACED,
                "invalid B queue, rank or peer buy status",
            )
            previous = queue.index(symbol)
            if status != "deferred":
                n = item["quantity"]
                require(
                    type(n) is int and 0 < n <= target and n % orders.LOT == 0
                    and orders.asset(symbol).valid_price(number(item["limit"])),
                    "invalid reserved peer purchase",
                )
                fields.update(("quantity", "limit"))
                if status == "pending":
                    require(i == period.last, "stale peer buy")
                else:
                    fields.update(("execution_day", "result"))
                    require(
                        period.at(item["execution_day"]) == i+1
                        and item["result"] in (
                            base._FILLED if status == "filled" else disclosure._BUY_REJECT
                        ),
                        "unverified peer auction",
                    )
            require(item.keys() == fields, "invalid peer buy evidence")


def _positions(period, row, entries, exits, sales, by_day):
    """Reconstruct the portfolio only on trade and signal dates, including t-20."""
    opened, closed = defaultdict(list), defaultdict(list)
    for _, day, s, n, _ in entries:
        opened[period.at(day)].append((s, n))
    for _, day, s, n, *_ in sales:
        closed[period.at(day)].append((s, -n))
    starts = [period.at(event["signal"]) for event in exits]
    require(starts == sorted(set(starts)), "duplicate or misordered peer signal")
    earlier = {i-p.LAG for i in starts}
    require(all(i >= row["offset"] for i in earlier), "peer endpoint before launch")
    positions, snapshots = {}, {}
    for i in sorted(opened.keys() | closed.keys() | by_day.keys() | set(starts) | earlier):
        require(
            len(positions)+len(opened[i]) <= orders.SEATS and len(closed[i]) <= 1
            and not (opened[i] and closed[i]), "peer oversubscription or prefunding",
        )
        for s, n in closed[i]:
            require(s in positions, "unowned peer sale")
            _, shares = positions.pop(s)
            require(n >= shares and (n == shares or row["grants"]), "partial peer sale")
        for s, n in opened[i]:
            require(s not in positions, "added to occupied peer position")
            positions[s] = i, n
        require(
            all(x["symbol"] not in positions for x in by_day.get(i, ()))
            and len(positions)+len(by_day.get(i, ())) <= orders.SEATS,
            "peer purchase assumed a future vacancy",
        )
        if i in earlier or i in starts:
            snapshots[i] = positions.copy()
    if "trace" in row:
        require(
            row["trace"]["holdings"].keys() == positions.keys()
            and all(
                row["trace"]["holdings"][s][0] >= shares for s, (_, shares) in positions.items()
            ), "peer grants cannot explain the traced inventory",
        )
    if not row["grants"]:
        held = {s: q for s, (_, q) in positions.items()}
        require(base.costs.holdings_sha256(held) == row["holdings_sha256"], "peer inventory drift")
    return snapshots


def _quote(row, day, s, side, price, n):
    return orders.quote(row["stress"], s, day, side, price, n, tariffs=orders.HUAXIN)


def _offer(period, row, event, positions, seen):
    e, old = event["evidence"], event["symbol"]
    new, industry = e["candidate"], e["industry"]
    at = period.at(event["signal"])
    lag = at-p.LAG
    day = period.days[at]
    key = p.key(day, old, new)
    require(
        event["reason"] == "peer" and old == e["old"] and old != new and key not in seen
        and industry not in (None, "", "unknown") and period.at(e["day"]) == at
        and period.at(e["earlier"]) == lag and len(positions[at]) == orders.SEATS
        and old in positions[at] and positions[lag].get(old) == positions[at][old]
        and positions[at][old][0] == period.at(e["held_since"]) <= lag,
        "unverified peer ownership, company pair or signal date",
    )
    seen.add(key)
    for i, rank in ((lag, e["prior_rank"]), (at, e["rank"])):
        close = period.closes[i]
        queue = close["income"]
        require(
            type(rank) is int and 1 <= rank <= len(queue)
            and queue[rank-1].symbol == new and queue[rank-1].industry == industry
            and not any(v.symbol == old for v in queue) and new not in positions[i],
            "unverified peer membership",
        )
        for s, field in ((old, "old_mark"), (new, "new_mark")):
            watch = close.watch.get(s)
            if watch is None:
                continue
            require(watch.industry == industry, "different peer industry")
            if i == at and getattr(watch, "conservative", None) is not None:
                require(base._price(watch) == number(e[field]), "incorrect peer close")
    held, qty = e["held"], e["quantity"]
    initial = positions[at][old][1]
    floor, ceiling, tax, room = (
        number(e[k]) for k in ("sell_floor", "buy_ceiling", "latent_tax", "room")
    )
    require(
        type(held) is int and held >= initial and (held == initial or row["grants"])
        and type(qty) is int and qty > 0 and tax >= 0 and tax == tax.quantize(D(".01"))
        and orders.asset(old).valid_price(floor) and orders.asset(new).valid_price(ceiling)
        and (
            not event["orders"] or event["orders"][0][0] != event["signal"]
            or event["orders"][0][1:3] == [-held, e["sell_floor"]]
        ),
        "invalid peer quantities, tax or floor",
    )
    net = _quote(row, day, old, "sell", floor, held).cash_change-tax
    size, reserve = orders.buy(
        row["stress"], new, day, ceiling, min(room, net), tariffs=orders.HUAXIN,
    )
    sell = _quote(row, day, old, "sell", number(e["old_mark"]), held).total_cost
    buy = _quote(row, day, new, "buy", number(e["new_mark"]), qty).total_cost
    quality = p._quality(period.closes[at], old, new, held, qty, sell+buy+tax)
    require(
        qty == size and number(e["reserve"]) == reserve and number(e["sale_net"]) == net
        and number(e["sell_cost"]) == sell and number(e["buy_cost"]) == buy
        and number(e["total_cost"]) == sell+buy+tax and e["quality"] == r.encoded(quality),
        "peer funding or annual cash comparison changed",
    )


def _reinvestment(row, period, event, signals, first):
    sale, item = event["sale"], event["replacement"]
    e = event["evidence"]
    s, status = e["candidate"], item["status"]
    stamp, px = event["filled"]
    i = period.at(stamp)
    day = period.days[i]
    actual = _quote(row, day, event["symbol"], "sell", number(px), -event["orders"][-1][1])
    tax, net = number(sale["tax"]), number(sale["net"])
    require(
        sale["day"] == stamp == item["signal"] and item["symbol"] == s
        and sale["quantity"] == -event["orders"][-1][1] and sale["price"] == px
        and number(sale["cost"]) == actual.total_cost
        and number(sale["cash_change"]) == actual.cash_change and tax >= 0
        and tax == tax.quantize(D(".01")) and net == actual.cash_change-tax,
        "invalid peer sale or actual tax",
    )
    candidate = next((v for v in period.closes[i]["income"] if v.symbol == s), None)
    changed = bool(candidate and candidate.industry != e["industry"])
    require(
        status in (*_REPLACED, *_STOPPED)
        and (candidate is None) == (status == "left_queue")
        and changed == (status == "industry_changed")
        and len(signals) == int(status in _REPLACED),
        "wrong sale-close queue, industry or replacement order",
    )
    if status in (*_REPLACED, "insufficient"):
        budget, limit = number(item["budget"]), number(item["limit"])
        qty, reserve = orders.buy(
            row["stress"], s, day, limit, budget, e["quantity"], tariffs=orders.HUAXIN,
        )
        require(
            budget <= net and qty == item["quantity"] and (not qty) == (status == "insufficient")
            and number(item["reserve"]) == reserve and (not qty or reserve <= budget),
            "peer buy exceeded sale proceeds or authorized quantity",
        )
    if signals:
        signal, = signals
        require(
            signal["symbol"] == s and signal["status"] == status and signal["target"] == qty
            and (status == "deferred" or (
                signal["quantity"] == qty and signal["limit"] == item["limit"]
            ))
            and item.get("day") == signal.get("execution_day")
            and item.get("result") == signal.get("result"), "changed peer replacement attempt",
        )
    if status == "filled":
        price = number(item["price"])
        purchase = _quote(row, period.days[i+1], s, "buy", price, qty)
        require(
            first == [stamp, item["day"], s, qty, item["price"]]
            and number(item["cost"]) == purchase.total_cost
            and number(item["debit"]) == -purchase.cash_change <= reserve
            and "fallback" not in event, "unverified peer replacement fill",
        )
    elif first is not None:
        require(
            status != "pending" and period.at(first[0]) > i
            and event.get("fallback") == dict(day=first[1], symbol=first[2], quantity=first[3]),
            "incorrect or early fallback after peer rejection",
        )
    else:
        require("fallback" not in event, "unfunded fallback")
    return tax


def _account(row, period):
    if "trace" in row:
        trace = row["trace"]
        statement = trace["stock"]
        held = {s: n for s, (n, _) in trace["holdings"].items()}
        require(
            all(type(n) is int and n > 0 for n in held.values())
            and r.digest(statement) == row["stock_actions"]
            and statement["grant_events"] == row["grants"]
            and statement["supplemental"] is row["supplemental"]
            and statement["declined_rights"] == row["declined"]
            and number(statement["tax_debited"]) == number(row["tax"])
            and number(statement["cash_paid"]) == number(row["stock_gross"])
            and base.costs.holdings_sha256(held) == row["holdings_sha256"],
            "peer action, grant, tax or stock trace changed",
        )
    if row["name"] not in r.ACTIVE:
        return base._account(row, period)
    events = row["journal"]["exits"]
    core = []
    for e in events:
        extra = set() if e["filled"] is None else {"sale", "replacement", "fallback"}
        core.append({k: v for k, v in e.items() if k not in extra})

    def validate(account, clock, entries, exits, sales, sell_rejects):
        by_day, _, _ = disclosure._orders(account, clock, entries, exits, sell_rejects)
        _buys(clock, by_day, {clock.at(v[1]) for v in sales})
        positions = _positions(clock, row, entries, exits, sales, by_day)
        seen, statuses, tax, prev = set(), Counter(), D(), -1
        for event in events:
            _offer(clock, row, event, positions, seen)
            i = clock.at(event["signal"])
            require(i > prev, "concurrent peer orders")
            prev = clock.at(event["filled"][0]) if event["filled"] else clock.last+1
            require(not any(i <= d < prev for d in by_day), "purchase before sale settled")
            if event["filled"]:
                first = next((v for v in entries if clock.at(v[0]) >= prev), None)
                tax += _reinvestment(row, clock, event, by_day.get(prev, ()), first)
                statuses[event["replacement"]["status"]] += 1
        audit = row["audit"]
        require(
            number(row["tax"]) == tax and base._count(audit, "exit_peer_signals") == len(events)
            and base._count(audit, "peer_fills") == statuses["filled"]
            and base._count(audit, "peer_orders") == sum(
                statuses[v] for v in ("pending", "rejected", "filled")
            )
            and all(
                base._count(audit, "peer_"+v) == statuses[v]
                for v in (*_STOPPED, "deferred", "rejected")
            ), "peer status totals or aggregate tax changed",
        )

    copy = dict(row, journal=dict(row["journal"], exits=core))
    return base._account(copy, period, disclosure=validate)


def _layer(period, rows, supplemental, stress):
    result = base._layer(period, rows, supplemental, stress)
    if rows[0][0]["name"] not in r.ACTIVE:
        return result
    events = [e for row, ok in rows if ok is not None for e in row["journal"]["exits"]]
    sales = [e for e in events if e["filled"]]
    bought = [e for e in sales if e["replacement"]["status"] == "filled"]
    keys = [(e["signal"], e["symbol"], e["evidence"]["candidate"]) for e in events]
    result["substitutions"] = dict(
        signals=len(events), sold=len(sales), bought=len(bought),
        distinct_signals=len(set(keys)), old_companies=len({v[1] for v in keys}),
        new_companies=len({v[2] for v in keys}),
        statuses=dict(Counter(e["replacement"]["status"] for e in sales)),
        quality=dict(Counter(e["evidence"]["quality"]["status"] for e in events)),
        fallback=sum("fallback" in e for e in sales),
        tax=sum((number(e["sale"]["tax"]) for e in sales), D()),
        net_sale_proceeds=sum((number(e["sale"]["net"]) for e in sales), D()),
        replacements_paid=sum((number(e["replacement"]["debit"]) for e in bought), D()),
    )
    return result


def audit(result, menus, scope):
    """Validate order, cash and endpoint evidence. Only the live replay sees market bands."""
    try:
        r._check_scope(scope)
        base.report._contract(result)
        r.validate(result)
        base.report.paired._check(result, p.DIRECT, base.report.BASE, 60, schedule="huaxin")
        days = tuple(menus)
        require(
            len(days) == 1440 and list(days) == sorted(set(days))
            and all(type(d) is date and menus[d].day == d for d in days)
            and r.digest(base.selection.evidence(days, {d: menus[d].close for d in days}))
            == r.base.PANEL, "different authenticated peer close panel",
        )
        windows = [result["continuous"], *result["windows"]]
        base.report._check_scenario(windows, result.get("non_subscription"))
        records, groups = [], {}
        with localcontext(Context(prec=28)):
            for i, window in enumerate(windows):
                subset = days if not i else days[(i-1)*240:i*240]
                stamp, layers = base._window(
                    window, base._Period(subset, menus), r.NAMES, r.NAMES[2:], not i,
                    account=_account, layer=_layer, daily=(r.HOLD, *r.ACTIVE),
                )
                records.append(stamp)
                if not i:
                    groups = layers
        return r.encoded(dict(
            version=VERSION, plan=r.PLAN, scope_sha256=r.SCOPE, **r.rights.policy.FLAGS,
            requested_primary=p.PRIMARY, primary_tested=False, diagnostic_only=True,
            automatic_promotion=False, non_subscription="non_subscription" in result,
            interval=60, panel_sha256=r.base.PANEL, continuous=records[0], windows=records[1:],
            groups=groups,
            live_only_checks=[
                "order_bands", "first_viable", "sector_room", "tax_lots",
                "untraced_grant_adjusted_inventory",
            ],
        ))
    except (KeyError, IndexError, TypeError, AttributeError, DecimalException, ZeroDivisionError):
        raise ValueError("invalid peer journal or evidence") from None
