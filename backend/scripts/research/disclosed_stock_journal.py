"""Read-only checks for the original-annual-report reconstruction at each decision close.

Raw receipt timing, eligibility of missing reports, and why an eligible name could
not fit the cash/limit budget cannot be recovered from this account journal.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal as D, DecimalException, localcontext

from scripts.research import (
    disclosed_stock_policy as policy,
    pure_stock_journal as base,
    replay_disclosed_stock as replay,
)

VERSION = "disclosed_stock_journal_v2"
orders, require, number, count = base.orders, base._require, base._number, base._count
_RULES = policy.contract()
_DENIED = (
    "incomplete_report", "not_profitable", "cash_shortfall",
    "incomplete_comparisons", "not_sustained",
)
_REVIEW = (
    "industry_unavailable", "missing_report", "older_report", "incomplete_report", "new_report",
)
_FILTERS = (*_DENIED, "not_ordinary", "missing_report", "industry_quota")
_METRICS = {
    "buys": ("signals", "orders", "filled", "rejected", "deferred", "pending"),
    "entry_checks": (*_FILTERS, "eligible", "eligible_without_buy_signal"),
    "holding": (
        "position_closes", "awaiting_sale", "no_active_exit_rule", "unattributed",
        "industry_from_exit_only", "unchanged", "exit_signals", "continued_after_new_report",
        *_REVIEW,
    ),
}
_BUY_REJECT = {
    "action_or_halt", "outside_listing", "suspended", "unknown_status", "missing_band",
    "no_trusted_open", "buy_permission", "missing_or_off_tick", "inconsistent_band",
    "limit_outside_band", "limit_up", "above_limit",
}


def _level(item):
    """Recompute the entry gates using only this document's printed columns."""
    parent, cash = item.parent_holder_net_profit, item.act_cash_flow_net
    if None in (item.revenue, parent, item.adjusted_parent_profit, cash):
        return 0
    if min(item.revenue, parent, item.adjusted_parent_profit) <= 0:
        return 1
    if cash < parent:
        return 2
    older = [item.prior.get(item.year - k) for k in (1, 2)]
    if any(not p or p[policy.PARENT] is None or p[policy.CASH] is None for p in older):
        return 3
    if any(p[policy.PARENT] <= 0 for p in older):
        return 4
    with localcontext(prec=48):
        excess = cash - parent + sum(p[policy.CASH] - p[policy.PARENT] for p in older)
    return 5 if excess >= 0 else 4


def _causes(item):
    return [
        cause for cause, hit in (
            ("nonpositive_parent", item.parent_holder_net_profit <= 0),
            ("nonpositive_adjusted", item.adjusted_parent_profit <= 0),
            ("negative_operating_cash", item.act_cash_flow_net < 0),
        ) if hit
    ]


class _Period(base._Period):
    def __init__(self, days, menus):
        super().__init__(days, menus)
        self.reports = tuple(menus[d].reports for d in days)
        self._levels, self._gates, self._peers = {}, {}, {}

    def visible(self, i, s):
        item = self.reports[i].get(s)
        if item is None:
            return None
        day = self.days[i]
        require(
            isinstance(item, policy.Observation) and item.symbol == s and item.day < day
            and (item.year == day.year - 1 or day.month <= 4 and item.year == day.year - 2),
            "unavailable disclosure at decision close",
        )
        if id(item) not in self._levels:
            self._levels[id(item)] = _level(item)
        require(self._levels[id(item)] == item.level, "wrong financial eligibility level")
        return item

    def peers(self, i):
        """Recreate quotas independently by slicing each industry's profitable list."""
        if i not in self._peers:
            profit = self.gates(i, "value", 2)
            cash = self.gates(i, "value", 3)
            by_industry, slots = defaultdict(list), Counter()
            candidates = self.closes[i]["value"]
            for p in candidates:
                if profit[p.symbol] == "eligible":
                    by_industry[p.industry].append(p.symbol)
                if cash[p.symbol] == "eligible":
                    slots[p.industry] += 1
            keep = {s for sector, n in slots.items() for s in by_industry[sector][:n]}
            require(
                Counter(p.industry for p in candidates if p.symbol in keep) == slots,
                "unequal industry quotas",
            )
            self._peers[i] = (
                tuple(p.symbol for p in candidates if cash[p.symbol] == "eligible"),
                tuple(p.symbol for p in candidates if p.symbol in keep),
            )
        return self._peers[i]

    def gates(self, i, queue, minimum, match=False):
        key = i, queue, minimum, match
        if key not in self._gates:
            selected = self.peers(i)[1] if match else None
            results = {}
            for pick in self.closes[i][queue]:
                s = pick.symbol
                if pick.industry not in policy.ORDINARY:
                    reason = "not_ordinary"
                elif minimum and (item := self.visible(i, s)) is None:
                    reason = "missing_report"
                elif minimum and item.level < minimum:
                    reason = _DENIED[item.level]
                elif match and s not in selected:
                    reason = "industry_quota"
                else:
                    reason = "eligible"
                results[s] = reason
            self._gates[key] = results
        return self._gates[key]


@dataclass(slots=True)
class _Owner:
    quantity: int
    report: policy.Observation | None
    uncertain: policy.Observation | None = None


def _reference(item):
    if item is None:
        return None
    return dict(year=item.year, day=str(item.day), batch_id=item.batch_id, sha256=item.sha256)


def _entry(event, period, i, rule, minimum, gates):
    rank, s, target = event["rank"], event["symbol"], event["target"]
    queue = period.closes[i][rule["queue"]]
    require(
        type(rank) is int and 1 <= rank <= len(queue) and queue[rank - 1].symbol == s
        and queue[rank - 1].industry == event["industry"] and gates[s] == "eligible"
        and queue[rank - 1].source == event["queue"] == rule["queue"]
        and event["entry"] == rule["entry"] and type(target) is int
        and 0 < target <= orders.MAX_ORDER and target % orders.LOT == 0,
        "unverified purchase rank, industry or quantity",
    )
    item = period.visible(i, s) if minimum else None
    require(event["report"] == _reference(item), "purchase used different disclosure")
    fields = {
        "symbol", "signal", "industry", "queue", "rank", "entry", "target", "status", "report",
    }
    status = event["status"]
    if status != "deferred":
        fields.update(("quantity", "limit"))
        n = event["quantity"]
        require(
            type(n) is int and 0 < n <= target and n % orders.LOT == 0
            and orders.asset(s).valid_price(number(event["limit"])), "invalid purchase order",
        )
        if status == "pending":
            require(i == period.last, "stale pending purchase")
        else:
            fields.update(("execution_day", "result"))
            require(
                status in ("filled", "rejected") and period.at(event["execution_day"]) == i + 1
                and event["result"] in (base._FILLED if status == "filled" else _BUY_REJECT),
                "unverified purchase result",
            )
    require(event.keys() == fields, "missing or unexpected purchase evidence")
    return item


def _order(row, period, s, signal, n, limit, day, result):
    quote = orders.quote(
        row["stress"], s, period.days[period.at(signal)], "buy" if n > 0 else "sell",
        number(limit), abs(n), tariffs=orders.HUAXIN,
    )
    reserve = max(D(), -quote.cash_change)
    return signal, day, s, n, limit, reserve, result


def _orders(row, period, entries, exits, sell_rejects):
    """Rebuild the log in auction order, then reconcile fills and both sides' rejections."""
    buys = row["journal"]["buy_signals"]
    require(type(buys) is list, "missing purchase decisions")
    activity, rejected, logs, filled = Counter(), Counter(), [], []
    by_day = defaultdict(list)
    previous = (-1, -1)
    for event in buys:
        i, rank, status = period.at(event["signal"]), event["rank"], event["status"]
        require(i >= row["offset"] and (i, rank) > previous, "misordered purchase decisions")
        previous = i, rank
        by_day[i].append(event)
        activity[status] += 1
        if status in ("rejected", "filled"):
            s = event["symbol"]
            line = _order(
                row, period, s, event["signal"], event["quantity"], event["limit"],
                event["execution_day"], event["result"],
            )
            logs.append(((i, 1, rank), line))
            if status == "rejected":
                rejected[event["result"]] += 1
            else:
                filled.append(line)
    for entry, order in zip(entries, filled, strict=True):
        require(
            tuple(entry[:4]) == order[:4] and number(entry[4]) <= number(order[4]),
            "purchase does not match actual entry",
        )
    for event in exits:
        for signal, n, limit, day, result in event["orders"]:
            if day is not None:
                s = event["symbol"]
                line = _order(row, period, s, signal, n, limit, day, result)
                logs.append(((period.at(signal), 0, s), line))
    a = row["audit"]
    require(
        replay.digest([line for _, line in sorted(logs)]) == row["orders_sha256"]
        and count(a, "buy_signals") == len(buys)
        and count(a, "buy_deferred") == activity["deferred"]
        and count(a, "buy_rejects") == activity["rejected"]
        and row["pending"] == activity["pending"] + count(a, "exit_pending")
        and all(count(a, "reject_" + k) == v for k, v in (rejected + sell_rejects).items()),
        "purchase counts, rejections or frozen order log changed",
    )
    activity["signals"] = len(buys)
    activity["orders"] = len(buys) - activity["deferred"]
    return by_day, activity, rejected


def _review(period, i, s, owner, event, stats):
    """Absence of the market's sector label cannot be converted into a financial verdict."""
    close = period.closes[i]
    watch = close.watch.get(s)
    industry = watch.industry if watch is not None else None
    if industry is None:
        industry = next((
            p.industry for q in ("income", "value") for p in close[q] if p.symbol == s
        ), None)
    item = period.visible(i, s)
    if industry is None and event is None:
        stats["unattributed"] += 1
        if item is not None and item != owner.report and (not item.level or not _causes(item)):
            owner.uncertain = item
        return
    if industry is None:
        industry = event["evidence"]["industry"]
        stats["industry_from_exit_only"] += 1
    causes = []
    if industry not in policy.ORDINARY:
        status = "industry_unavailable"
    elif item is None:
        status = "missing_report"
    elif item is owner.report or item == owner.report:
        status = "unchanged"
    elif (item.year, item.day) < (owner.report.year, owner.report.day):
        status = "older_report"
    else:
        require(
            (item.year, item.day) > (owner.report.year, owner.report.day),
            "conflicting annual disclosure",
        )
        status = "new_report" if item.level else "incomplete_report"
        if item.level:
            causes = _causes(item)
        if item == owner.uncertain:
            status = "unattributed"
        owner.report, owner.uncertain = item, None
    stats[status] += 1
    require(bool(causes) == (event is not None), "missing or unsupported deterioration decision")
    if causes:
        expected = dict(industry=industry, causes=causes, report=item.evidence())
        require(event["evidence"] == replay.encoded(expected), "deterioration evidence changed")
        stats["exit_signals"] += 1
    elif status == "new_report":
        stats["continued_after_new_report"] += 1


def _decisions(row, period, buys, exits, sales):
    rule = _RULES[row["name"]]
    minimum = len(rule["entry_tests"]) - 1
    review = rule["sell"] == "deterioration"
    events, openings = defaultdict(dict), defaultdict(list)
    gates, holding, causes, completed = Counter(), Counter(), Counter(), Counter()
    previous = (-1, "")
    for event in exits:
        i, s = period.at(event["signal"]), event["symbol"]
        require(
            review and event["reason"] == "deterioration" and i >= row["offset"]
            and (i, s) > previous, "unexpected or duplicate disclosure exit",
        )
        previous = i, s
        events[i][s] = event
    for _, stamp, s, _, _, _ in sales:
        openings[period.at(stamp)].append(s)
    held, live, new = {}, set(), {}
    for i in range(row["offset"], len(period.days)):
        for s in openings.get(i, ()):
            require(s in live and s in held, "unowned disclosure sale")
            del held[s]
            live.remove(s)
        held.update(new)
        new.clear()
        holding["position_closes"] += len(held)
        holding["awaiting_sale"] += len(live)
        started = events.get(i, {})
        require(started.keys() <= held.keys() and not live & started.keys(), "invalid exit owner")
        if review:
            for s, owner in held.items():
                if s not in live:
                    _review(period, i, s, owner, started.get(s), holding)
        else:
            holding["no_active_exit_rule"] += len(held)
        for s, event in started.items():
            size = held[s].quantity
            for _, n, *_ in event["orders"]:
                require(-n >= size and (row["grants"] or -n == size), "incomplete disclosure sale")
                size = -n
            key = "+".join(event["evidence"]["causes"])
            causes[key] += 1
            completed[key] += event["filled"] is not None
            live.add(s)
        pending = buys.get(i, ())
        require(len(held) + len(pending) <= orders.SEATS, "purchase anticipated a sale")
        if len(held) < orders.SEATS:
            options = period.gates(i, rule["queue"], minimum, row["name"] == policy.SAME_INDUSTRY)
            for s, label in options.items():
                if s not in held:
                    gates[label] += 1
            for event in pending:
                s = event["symbol"]
                require(s not in held and s not in new, "added to an occupied seat")
                item = _entry(event, period, i, rule, minimum, options)
                if event["status"] == "filled":
                    new[s] = _Owner(event["quantity"], item)
    a = row["audit"]
    require(
        count(a, "holding_days") == holding["position_closes"]
        and all(count(a, "entry_" + k) == gates[k] for k in _FILTERS)
        and all(count(a, "review_" + k) >= holding[k] for k in _REVIEW)
        and sum(count(a, "review_" + k) - holding[k] for k in _REVIEW) <= holding["unattributed"],
        "unreconciled candidate filters or holding reviews",
    )
    if not row["grants"]:
        require(
            base.costs.holdings_sha256({s: v.quantity for s, v in held.items()})
            == row["holdings_sha256"], "disclosure inventory changed",
        )
    gates["eligible_without_buy_signal"] = gates["eligible"] - count(a, "buy_signals")
    return dict(entry_checks=gates, holding=holding, causes=causes, causes_filled=completed)


def _account(row, period):
    details = {}

    def verify(account, clock, entries, exits, sales, sell_rejects):
        buys, activity, rejected = _orders(account, clock, entries, exits, sell_rejects)
        details.update(buys=activity, buy_rejections=rejected)
        details.update(_decisions(account, clock, buys, exits, sales))

    counts = base._account(row, period, disclosure=verify if row["name"] in _RULES else None)
    return counts, details


def _layer(period, rows, supplemental, stress):
    results = base._layer(
        period, [(row, data[0] if data else None) for row, data in rows], supplemental, stress,
    )
    if rows[0][0]["name"] in _RULES:
        for key in (*_METRICS, "buy_rejections", "causes", "causes_filled"):
            totals = Counter(dict.fromkeys(_METRICS.get(key, ()), 0))
            for _, data in rows:
                if data is not None:
                    totals.update(data[1][key])
            results[key] = dict(totals)
    return results


def _same_lists(row):
    """Check the full account, allowing only the different labels for identical screens."""
    result = {k: v for k, v in row.items() if k != "name"}
    if "blocked" not in row:
        audit = dict(row["audit"])
        audit["matched_out"] = audit.pop("entry_cash_shortfall", 0) + audit.pop(
            "entry_industry_quota", 0,
        )
        buys = [
            {k: v for k, v in event.items() if k != "entry"}
            for event in row["journal"]["buy_signals"]
        ]
        result.update(audit=audit, journal=dict(row["journal"], buy_signals=buys))
    return result


def _same_fills(row):
    # Different unfilled attempts are possible when the two shortlists diverge.
    omit = {"name", "audit", "journal", "trace", "orders_sha256", "fills_sha256", "pending"}
    return {k: v for k, v in row.items() if k not in omit}


def _acquired(period, rows):
    """A held seat keeps its acquisition industry here. This is not daily market value."""
    distribution = defaultdict(lambda: dict(fills=0, notional=D(), seat_days=0))
    for row in rows:
        seats = 0
        for signal, stamp, s, n, price in row["journal"]["entries"]:
            candidates = period.closes[period.at(signal)]["value"]
            industry, = [p.industry for p in candidates if p.symbol == s]
            held = len(period.days) - period.at(stamp)
            group = distribution[industry]
            group["fills"] += 1
            group["notional"] += n * number(price)
            group["seat_days"] += held
            seats += held
        require(seats == count(row["audit"], "holding_days"), "unmatched industry seat days")
    return dict(sorted(distribution.items()))


def _industry_control(window, period):
    pair = policy.PRIMARY, policy.SAME_INDUSTRY
    lists = [(day, *period.peers(i)) for i, day in enumerate(period.days)]
    proof = replay.industry_evidence(lists)
    last_change = max((i for i, (_, a, b) in enumerate(lists) if a != b), default=-1)
    grid = {
        (r["name"], r["supplemental"], r["stress"], r["offset"]): r
        for r in window["accounts"] if r["interval"] == 60 and r["name"] in pair
    }
    layers = []
    for extra, stress in base.report.SCENARIOS:
        # Match the same complete starts in both cost layers of this settlement.
        common = [
            i for i in base.pairs.OFFSETS
            if all("blocked" not in grid[n, extra, c, i] for c in base.pairs.FLAGS for n in pair)
        ]
        changed, identical_lists = [], []
        for i in base.pairs.OFFSETS:
            left, right = (grid[n, extra, stress, i] for n in pair)
            if i > last_change:
                require(
                    _same_lists(left) == _same_lists(right),
                    "identical industry lists produced different accounts",
                )
                identical_lists.append(i)
            if "blocked" in left or "blocked" in right:
                continue
            if left["execution_sha256"] == right["execution_sha256"]:
                require(_same_fills(left) == _same_fills(right), "same fills changed economics")
            elif i in common:
                changed.append(i)
        layers.append(dict(
            supplemental=extra, stress=stress, paired=len(common), offsets=common,
            identical_list_offsets=identical_lists, changed_execution_offsets=changed,
            changed_executions=len(changed),
            acquired={
                n: _acquired(period, [grid[n, extra, stress, i] for i in common]) for n in pair
            },
        ))
    return dict(
        lists=proof, by_settlement=layers, interval=60,
        industry_basis="filled_notional_and_seat_days_at_acquisition_industry",
    )


def audit(result, menus):
    """Validate the complete grid, reporting each continuous 60-session layer just once."""
    try:
        names, config = result["names"], result["rules"]
        require(
            tuple(names) == replay.NAMES and result["plan"] == policy.PLAN
            and result["version"] == policy.VERSION and result["automatic_promotion"] is False
            and result["book_version"] == base.ledger.VERSION
            and result["fill_version"] == orders.VERSION
            and base.costs.digest(result["data"]) == base.report.panel.INPUT_SHA
            and result["issuer"]["sha256"] == replay.study.PRICE_PROOF,
            "different disclosure account experiment",
        )
        base.report.paired._check(result, policy.PRIMARY, base.report.BASE, 60, schedule="huaxin")
        days = tuple(menus)
        require(len(days) == 1440 and all(type(d) is date for d in days), "invalid calendar")
        panel = base.selection.evidence(days, {d: menus[d].close for d in days})
        proof = replay.evidence(menus)
        rules = replay.encoded(replay.base.rules(panel, config["legacy_checks"]))
        expected = replay.rules(rules, proof, config["filing_provenance"])
        require(
            proof["ordinary_complete"]["value"]
            and replay.digest(expected) == replay.digest(config),
            "unmatched stock menu, document versions or filing controls",
        )
        windows = [result["continuous"], *result["windows"]]
        base.report._check_scenario(windows, result.get("non_subscription"))
        active = (*replay.CONTROL[2:], *policy.NAMES)
        groups, spans = {}, []
        with localcontext(Context(prec=56)):
            for i, window in enumerate(windows):
                days_in_window = days if i == 0 else days[(i - 1) * 240:i * 240]
                period = _Period(days_in_window, menus)
                record, layers = base._window(
                    window, period, names, active, not i,
                    account=_account, layer=_layer, daily=active,
                )
                record["industry_control"] = _industry_control(window, period)
                spans.append(record)
                if not i:
                    require(
                        record["industry_control"]["lists"] == proof["industry_control"],
                        "different reconstructed industry-control lists",
                    )
                    groups = layers
        return dict(
            version=VERSION, plan=policy.PLAN, industry_plan=policy.INDUSTRY_PLAN,
            research_only=True, ex_post=True,
            automatic_promotion=False, pit_verified=False, interval=60,
            non_subscription="non_subscription" in result, panel_sha256=config["panel_sha256"],
            disclosures_sha256=config["disclosures_sha256"], filing_sha256=config["filing_sha256"],
            continuous=spans[0], windows=spans[1:], groups=groups,
            cause_basis="one_combination_per_exit_signal",
            holding_basis="position_closes_with_unobservable_industry_separate",
        )
    except (KeyError, TypeError, AttributeError, IndexError, DecimalException):
        raise ValueError("missing or malformed disclosure journal evidence") from None
