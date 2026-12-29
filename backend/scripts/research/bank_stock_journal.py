"""Offline reconstruction of bank screens, holdings reviews and the matched bank counts."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Context, DecimalException, localcontext

from scripts.research import (
    bank_stock_policy as policy,
    disclosed_stock_journal as annual,
    pure_stock_journal as base,
    replay_bank_stock as replay,
)

VERSION = "bank_stock_journal_v1"
require, count, number = base._require, base._count, base._number
_RULES = policy.contract()
_DENIED = ("incomplete_report", "profit_decline", "quality_decline")
_FILTERS = (*_DENIED, "missing_report", "bank_quota")
_REVIEWS = ("not_bank", "missing_or_incomplete", "first_reference", "no_new_year", "new_year")


def _level(item):
    now, prior = item.parent_holder_net_profit, item.prior_parent_holder_net_profit
    npl, old_npl = item.npl_ratio, item.prior_npl_ratio
    coverage, old_coverage = item.provision_coverage_ratio, item.prior_provision_coverage_ratio
    if None in (now, prior, npl, old_npl, coverage, old_coverage):
        return 0
    if min(now, prior) <= 0 or now < prior:
        return 1
    return 3 if npl <= old_npl and coverage >= old_coverage else 2


class _Period(base._Period):
    def __init__(self, days, menus):
        super().__init__(days, menus)
        self.reports = tuple(menus[d].reports for d in days)
        self._gates, self._lists, self._verified = {}, {}, set()

    def visible(self, i, s):
        item, day = self.reports[i].get(s), self.days[i]
        if item is None:
            return None
        require(
            isinstance(item, policy.Observation) and item.symbol == s and item.day < day
            and (item.year == day.year-1 or day.month <= 4 and item.year == day.year-2),
            "bank report unavailable at close",
        )
        if id(item) not in self._verified:
            require(_level(item) == item.level, "wrong bank quality level")
            self._verified.add(id(item))
        return item

    def lists(self, i):
        if i not in self._lists:
            quality, eligible = [], []
            for p in self.closes[i]["income"]:
                if p.industry in policy.BANKS:
                    item = self.visible(i, p.symbol)
                    if item and item.level >= 2:
                        eligible.append(p.symbol)
                        if item.level == 3:
                            quality.append(p.symbol)
            self._lists[i] = tuple(quality), tuple(eligible[:len(quality)])
        return self._lists[i]

    def gates(self, i, name):
        key = i, name
        if key not in self._gates:
            level = len(_RULES[name]["bank_entry_tests"])
            gates = {}
            for p in self.closes[i]["income"]:
                label = "eligible"
                if p.industry in policy.BANKS:
                    item = self.visible(i, p.symbol)
                    if item is None:
                        label = "missing_report"
                    elif item.level < level:
                        label = _DENIED[item.level]
                    elif name == policy.PEER and p.symbol not in self.lists(i)[1]:
                        label = "bank_quota"
                gates[p.symbol] = label
            self._gates[key] = gates
        return self._gates[key]


@dataclass(slots=True)
class _Owner:
    quantity: int
    industry: str
    report: policy.Observation | None


def _review(period, i, s, owner, change, event, stats):
    if change is not None:
        require(change.strip() and change != owner.industry, "redundant industry change")
        owner.industry = change
        stats["industry_changes"] += 1
    close = period.closes[i]
    watch = close.watch.get(s)
    if watch is not None:
        require(watch.industry == owner.industry, "bank holding label changed")
    else:
        stats["industry_from_ledger_only"] += 1
    item, anchor = period.visible(i, s), owner.report
    reasons = []
    if owner.industry not in policy.BANKS:
        status = "not_bank"
    elif item is None or item.level == 0:
        status = "missing_or_incomplete"
    elif anchor is None:
        status, owner.report = "first_reference", item
    elif item.year <= anchor.year:
        status = "no_new_year"
    else:
        status, owner.report = "new_year", item
        if item.parent_holder_net_profit <= 0:
            reasons.append("nonpositive_parent")
        if (
            item.prior_npl_ratio < item.npl_ratio
            and item.prior_provision_coverage_ratio > item.provision_coverage_ratio
        ):
            reasons.append("npl_up_and_coverage_down")
    stats[status] += 1
    require(bool(reasons) == (event is not None), "missing or premature bank exit")
    if reasons:
        expected = dict(
            industry=owner.industry, causes=reasons, previous=annual._reference(anchor),
            report=item.evidence(),
        )
        require(event["evidence"] == replay.encoded(expected), "bank exit proof differs")
    elif status == "new_year":
        stats["continued_after_new_year"] += 1


def _decisions(row, period, buys, events, sales):
    name, a = row["name"], row["audit"]
    rule, review = _RULES[name], name == policy.EXIT
    starts, changes, sold = defaultdict(dict), defaultdict(dict), defaultdict(list)
    gates, holding, reasons, filled = Counter(), Counter(), Counter(), Counter()
    previous = (-1, "")
    for event in events:
        i, s = period.at(event["signal"]), event["symbol"]
        require(
            review and event["reason"] == "deterioration"
            and i >= row["offset"] and (i, s) > previous, "duplicate or unsupported bank exit",
        )
        starts[i][s] = event
        previous = i, s
    previous = (-1, "")
    for stamp, s, industry in row["journal"]["industry_changes"]:
        i = period.at(stamp)
        require(
            review and i >= row["offset"] and (i, s) > previous and isinstance(industry, str),
            "invalid account industry change",
        )
        changes[i][s] = industry
        previous = i, s
    for _, day, s, *_ in sales:
        sold[period.at(day)].append(s)
    held, live, new = {}, set(), {}
    for i in range(row["offset"], len(period.days)):
        for s in sold.get(i, ()):
            require(s in live and s in held, "bank sale without owned active intent")
            del held[s]
            live.remove(s)
        held.update(new)
        new.clear()
        holding["position_closes"] += len(held)
        holding["awaiting_sale"] += len(live)
        started, labels = starts.get(i, {}), changes.get(i, {})
        require(
            (started.keys() | labels.keys()) <= (held.keys()-live),
            "unowned bank decision or label change",
        )
        if review:
            for s, owner in held.items():
                if s not in live:
                    _review(period, i, s, owner, labels.get(s), started.get(s), holding)
        else:
            holding["no_active_exit_rule"] += len(held)
        for s, event in started.items():
            size = held[s].quantity
            for _, n, *_ in event["orders"]:
                require(-n >= size and (row["grants"] or -n == size), "partial bank sale")
                size = -n
            reason = "+".join(event["evidence"]["causes"])
            reasons[reason] += 1
            filled[reason] += event["filled"] is not None
            live.add(s)
        pending = buys.get(i, ())
        require(len(held)+len(pending) <= base.orders.SEATS, "bank purchase anticipated sale")
        if len(held) < base.orders.SEATS:
            options = period.gates(i, name)
            for s, label in options.items():
                if s not in held:
                    gates[label] += 1
            for event in pending:
                s, industry = event["symbol"], event["industry"]
                require(s not in held and s not in new, "addition to existing bank seat")
                bank = industry in policy.BANKS
                item = annual._entry(event, period, i, rule, bank, options)
                if event["status"] == "filled":
                    new[s] = _Owner(event["quantity"], industry, item)
                    gates["bank_fills" if bank else "other_fills"] += 1
    require(
        count(a, "holding_days") == holding["position_closes"]
        and all(count(a, "entry_"+k) == gates[k] for k in _FILTERS)
        and all(count(a, "review_"+k) == holding[k] for k in _REVIEWS),
        "bank holding reviews or purchase filters differ",
    )
    if not row["grants"]:
        require(
            base.costs.holdings_sha256({s: owner.quantity for s, owner in held.items()})
            == row["holdings_sha256"], "bank ending holdings changed",
        )
    gates["eligible_without_buy_signal"] = gates["eligible"]-count(a, "buy_signals")
    return dict(entry_checks=gates, holding=holding, causes=reasons, causes_filled=filled)


def _account(row, period):
    if row["name"] not in _RULES:
        return base._account(row, period), {}
    details = {}

    def verify(account, clock, entries, exits, sales, sell_rejects):
        buys, activity, rejected = annual._orders(account, clock, entries, exits, sell_rejects)
        details.update(buys=activity, buy_rejections=rejected)
        details.update(_decisions(row, period, buys, exits, sales))

    # Reuse the common signed order, fill, rejection and fee check on its original schema.
    journal = dict(row["journal"])
    require(type(journal.pop("industry_changes", None)) is list, "missing bank industry log")
    return base._account(dict(row, journal=journal), period, disclosure=verify), details


def _layer(period, rows, supplemental, stress):
    result = base._layer(
        period, [(r, value[0] if value else None) for r, value in rows], supplemental, stress,
    )
    if rows[0][0]["name"] in _RULES:
        for key in ("entry_checks", "holding", "causes", "causes_filled", "buys", "buy_rejections"):
            totals = Counter()
            for _, data in rows:
                if data:
                    totals.update(data[1][key])
            result[key] = dict(totals)
    return result


def _matched(row):
    normalized = annual._same_lists(row)
    if "audit" in normalized:
        a = normalized["audit"]
        a["matched_out"] += a.pop("entry_quality_decline", 0) + a.pop("entry_bank_quota", 0)
    return normalized


def _quota(period, window):
    pair = policy.PRIMARY, policy.PEER
    lists = [(day, *period.lists(i)) for i, day in enumerate(period.days)]
    last = max((i for i, (_, a, b) in enumerate(lists) if a != b), default=-1)
    rows = {
        (r["name"], r["supplemental"], r["stress"], r["offset"]): r
        for r in window["accounts"] if r["interval"] == 60 and r["name"] in pair
    }
    layers = []
    for extra, stress in base.report.SCENARIOS:
        paired = [
            i for i in base.pairs.OFFSETS
            if all("blocked" not in rows[n, extra, c, i] for n in pair for c in base.pairs.FLAGS)
        ]
        changed = []
        purchases = {k: Counter() for k in pair}
        for i in base.pairs.OFFSETS:
            left, right = (rows[k, extra, stress, i] for k in pair)
            if i > last:
                require(_matched(left) == _matched(right), "identical bank lists diverged")
            if "blocked" in left or "blocked" in right:
                continue
            if left["execution_sha256"] == right["execution_sha256"]:
                require(annual._same_fills(left) == annual._same_fills(right), "different bank NAV")
            elif i in paired:
                changed.append(i)
            if i in paired:
                for row in (left, right):
                    totals = purchases[row["name"]]
                    for signal, day, s, n, px in row["journal"]["entries"]:
                        queue = period.closes[period.at(signal)]["income"]
                        industry, = [p.industry for p in queue if p.symbol == s]
                        if industry in policy.BANKS:
                            totals["bank_fills"] += 1
                            totals["bank_notional"] += n*number(px)
                            totals["bank_seat_days"] += len(period.days)-period.at(day)
        layers.append(dict(
            supplemental=extra, stress=stress, paired=len(paired), offsets=paired,
            changed_executions=len(changed), changed_execution_offsets=changed,
            acquired={k: dict(v) for k, v in purchases.items()},
        ))
    return dict(lists=replay.bank_evidence(lists), by_settlement=layers)


def audit(result, menus):
    """Recheck both clocks in every period and aggregate the 60-session clock only."""
    try:
        base.report._contract(result)
        base.report.paired._check(result, policy.PRIMARY, base.report.BASE, 60, schedule="huaxin")
        days, config = tuple(menus), result["rules"]
        panel = base.selection.evidence(days, {day: menus[day].close for day in days})
        proof = replay.evidence(menus)
        expected = replay.rules(
            replay.base.rules(panel, config["legacy_checks"]), proof, config["filing_provenance"],
        )
        require(
            result["version"] == replay.SOURCE and len(days) == 1440
            and replay.digest(expected) == replay.digest(config), "different bank menu or proof",
        )
        windows = [result["continuous"], *result["windows"]]
        base.report._check_scenario(windows, result.get("non_subscription"))
        active = ("exit_daily", *policy.NAMES)
        groups, spans = {}, []
        with localcontext(Context(prec=56)):
            for i, window in enumerate(windows):
                period = _Period(days if i == 0 else days[(i-1)*240:i*240], menus)
                record, layers = base._window(
                    window, period, result["names"], active, not i,
                    account=_account, layer=_layer, daily=active,
                )
                record["bank_control"] = _quota(period, window)
                spans.append(record)
                if not i:
                    require(record["bank_control"]["lists"] == proof["bank_control"],
                            "different bank quota proof")
                    groups = layers
        return dict(
            version=VERSION, plan=policy.PLAN, research_only=True, ex_post=True,
            automatic_promotion=False, pit_verified=False, interval=60,
            non_subscription="non_subscription" in result, panel_sha256=config["panel_sha256"],
            disclosures_sha256=config["disclosures_sha256"], filing_sha256=config["filing_sha256"],
            continuous=spans[0], windows=spans[1:], groups=groups,
        )
    except (KeyError, TypeError, AttributeError, IndexError, DecimalException) as exc:
        raise ValueError("missing or malformed bank journal evidence") from exc
