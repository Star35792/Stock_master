"""Audit the complete B universe, first-event timing and same-report re-entry."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Context, DecimalException, localcontext

from scripts.research import (
    disclosed_stock_journal as annual,
    pure_stock_journal as base,
    pure_transition_policy as policy,
    replay_pure_transition as replay,
)

VERSION = "pure_transition_journal_v1"
require, count = base._require, base._count
_RULES = policy.contract()


class _Period(annual._Period):
    def __init__(self, days, menus):
        super().__init__(days, menus)
        self.invalidated = tuple(menus[d].invalidated for d in days)

    def candidates(self, i, exclude):
        key = i, exclude
        if key not in self._gates:
            labels = {}
            for p in self.closes[i]["income"]:
                item = self.visible(i, p.symbol) if p.industry in policy.annual.ORDINARY else None
                adverse = item is not None and item.level and annual._causes(item)
                labels[p.symbol] = "negative" if exclude and adverse else "eligible"
            self._gates[key] = labels
        return self._gates[key]


@dataclass(slots=True)
class _Owner:
    quantity: int
    industry: str
    previous: object = None


def _reason(period, i, s, old, item):
    if item is None or i == 0 or item.day < period.days[i-1]:
        return "no_new_disclosure"
    if old is None:
        return "no_reference"
    require(period.visible(i-1, s) == old, "incorrect prior-day reference")
    if old.year+1 != item.year:
        return "not_adjacent"
    if s in period.invalidated[i]:
        return "withdrawn"
    if not old.level or not item.level:
        return "incomplete"
    if annual._causes(old):
        return "already_negative"
    if not annual._causes(item):
        return "still_healthy"
    prior = item.prior.get(old.year, {})
    for key in (policy.annual.PARENT, policy.annual.CASH):
        if prior.get(key) is None:
            return "missing_comparable"
        if prior[key] != getattr(old, key):
            return "different_comparable"
    if (
        any(p.symbol == s for p in period.closes[i-1]["income"])
        and not any(p.symbol == s for p in period.closes[i]["income"])
    ):
        return "same_day_departure"
    return "transition"


def _review(period, i, s, owner, change, event, stats):
    if change is not None:
        require(change.strip() and change != owner.industry, "redundant transition label")
        owner.industry = change
        stats["industry_changes"] += 1
    w = period.closes[i].watch.get(s)
    if w is not None:
        require(owner.industry == w.industry, "different transition holding label")
    else:
        stats["industry_from_ledger_only"] += 1
    old, owner.previous = owner.previous, None
    if owner.industry in policy.annual.ORDINARY:
        item = owner.previous = period.visible(i, s)
        reason = _reason(period, i, s, old, item)
    else:
        reason = "other_industry"
    stats["review_"+reason] += 1
    require(bool(event) == (reason == "transition"), "missing or premature transition sale")
    if event:
        expected = dict(
            industry=owner.industry, previous_close=period.days[i-1], previous=old.evidence(),
            report=item.evidence(), causes=annual._causes(item),
        )
        require(event["evidence"] == replay.encoded(expected), "different transition receipts")


def _activity(row, period, entries, events, sales):
    """Separately attribute the execution friction of actual same-stock re-entry."""
    fills = {(key, s): (n, price) for key, _, s, n, price in entries}
    prices = {(day, s): (n, price) for _, day, s, n, _, price in sales}
    stats, seen, cases, sold = Counter(), set(), Counter(), Counter()
    by_symbol = defaultdict(list)
    for buy in row["journal"]["buy_signals"]:
        by_symbol[buy["symbol"]].append(buy)

    def friction(s, stamp, pair):
        n, px = pair
        quote = base.orders.quote(
            row["stress"], s, period.days[period.at(stamp)], "sell" if n < 0 else "buy",
            base._number(px), abs(n), tariffs=base.orders.HUAXIN,
        )
        return sum(getattr(quote, key) for key in base.ledger.FEES)

    for event in events:
        s = event["symbol"]
        report = event["evidence"]["report"]
        key = f"{s}/{report['year']}"
        require(key not in seen, "same bad report spent twice")
        seen.add(key)
        cases[key] += 1
        if not event["filled"]:
            continue
        day, _ = event["filled"]
        sold[key] += 1
        fee = friction(s, day, prices[day, s])
        stats["sale_friction"] += fee
        for buy in by_symbol[s]:
            signal = buy["signal"]
            if signal < day:
                continue
            same = buy["report"] == annual._reference(
                period.visible(period.at(event["signal"]), s),
            )
            if signal == day:
                stats["sale_day_signals"] += 1
                stats["sale_day_"+buy["status"]] += 1
            if same:
                stats["same_report_signals"] += 1
            if buy["status"] == "filled":
                stats["reacquired"] += 1
                if same:
                    stats["same_report_fills"] += 1
                    stats["round_trip_friction"] += fee+friction(
                        s, buy["execution_day"], fills[signal, s],
                    )
                break
    return dict(reentry=stats, company_years=cases, sold_company_years=sold)


def _decisions(row, period, buys, events, sales):
    name, audit = row["name"], row["audit"]
    rule, active = _RULES[name], name != policy.NEGATIVE
    starts, changes, sold = defaultdict(dict), defaultdict(dict), defaultdict(list)
    gates, stats, reasons, filled = Counter(), Counter(), Counter(), Counter()
    prev = (-1, "")
    for event in events:
        i, s = period.at(event["signal"]), event["symbol"]
        require(
            active and event["reason"] == "deterioration"
            and i >= row["offset"] and (i, s) > prev, "unsupported or duplicate sale",
        )
        starts[i][s], prev = event, (i, s)
    prev = (-1, "")
    for stamp, s, label in row["journal"]["industry_changes"]:
        i = period.at(stamp)
        require(
            active and (i, s) > prev and i >= row["offset"] and isinstance(label, str),
            "invalid transition industry history",
        )
        changes[i][s], prev = label, (i, s)
    for _, stamp, s, *_ in sales:
        sold[period.at(stamp)].append(s)
    held, live, new = {}, set(), {}
    for i in range(row["offset"], len(period.days)):
        for s in sold.get(i, ()):
            require(s in live and s in held, "sale without owned live intent")
            del held[s]
            live.remove(s)
        held.update(new)
        new.clear()
        stats["position_closes"] += len(held)
        stats["awaiting_sale"] += len(live)
        today, labels = starts.get(i, {}), changes.get(i, {})
        require((today.keys() | labels.keys()) <= held.keys()-live, "unowned transition")
        if active:
            for s, owner in held.items():
                if s not in live:
                    _review(period, i, s, owner, labels.get(s), today.get(s), stats)
        for s, event in today.items():
            size = held[s].quantity
            for _, quantity, *_ in event["orders"]:
                require(-quantity >= size and (row["grants"] or -quantity == size), "partial sale")
                size = -quantity
            reason = "+".join(event["evidence"]["causes"])
            reasons[reason] += 1
            filled[reason] += event["filled"] is not None
            live.add(s)
        planned = buys.get(i, ())
        require(len(held)+len(planned) <= base.orders.SEATS, "purchase anticipated sale")
        if len(held) < base.orders.SEATS:
            options = period.candidates(i, name != policy.PRIMARY)
            gates.update(v for s, v in options.items() if s not in held)
            for buy in planned:
                s, industry = buy["symbol"], buy["industry"]
                require(s not in held and s not in new, "duplicate B purchase")
                ordinary = industry in policy.annual.ORDINARY
                annual._entry(buy, period, i, rule, ordinary, options)
                if buy["status"] == "filled":
                    new[s] = _Owner(buy["quantity"], industry)
                    gates["ordinary_fills" if ordinary else "other_fills"] += 1
    require(
        count(audit, "holding_days") == stats["position_closes"]
        and count(audit, "entry_negative") == gates["negative"]
        and all(count(audit, k) == stats[k] for k in audit.keys() | stats.keys()
                if k.startswith("review_")), "B admission or holding counts differ",
    )
    if not row["grants"]:
        require(
            base.costs.holdings_sha256({s: o.quantity for s, o in held.items()})
            == row["holdings_sha256"], "different terminal B inventory",
        )
    return dict(entry_checks=gates, holding=stats, causes=reasons, causes_filled=filled)


def _account(row, period):
    if row["name"] not in _RULES:
        return base._account(row, period), {}
    details = {}

    def verify(account, clock, entries, exits, sales, sell_rejects):
        buys, activity, rejected = annual._orders(account, clock, entries, exits, sell_rejects)
        details.update(buys=activity, buy_rejections=rejected)
        details.update(_decisions(row, period, buys, exits, sales))
        details.update(_activity(row, period, entries, exits, sales))

    journal = dict(row["journal"])
    require(type(journal.pop("industry_changes", None)) is list, "missing industry changes")
    return base._account(dict(row, journal=journal), period, disclosure=verify), details


def _layer(period, rows, supplemental, stress):
    result = base._layer(
        period, [(r, value[0] if value else None) for r, value in rows], supplemental, stress,
    )
    if rows[0][0]["name"] in _RULES:
        for key in (
            "entry_checks", "holding", "causes", "causes_filled", "buys", "buy_rejections",
            "company_years", "sold_company_years", "reentry",
        ):
            values = Counter()
            for _, data in rows:
                if data:
                    values.update(data[1][key])
            result[key] = dict(values)
        result["unique_company_years"] = len(result["company_years"])
        result["unique_sales"] = len(result["sold_company_years"])
    return result


def audit(result, menus):
    """Reconcile 60- and 20-day grids, then summarize only the 60-day clock."""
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
            and replay.digest(expected) == replay.digest(config), "different transition menus",
        )
        windows = [result["continuous"], *result["windows"]]
        base.report._check_scenario(windows, result.get("non_subscription"))
        daily = ("exit_daily", *policy.NAMES)
        groups, spans = {}, []
        with localcontext(Context(prec=56)):
            for i, window in enumerate(windows):
                period = _Period(days if i == 0 else days[(i-1)*240:i*240], menus)
                record, layers = base._window(
                    window, period, result["names"], ("exit_hold", *daily), not i,
                    account=_account, layer=_layer, daily=daily,
                )
                spans.append(record)
                if not i:
                    groups = layers
        return dict(
            version=VERSION, plan=policy.PLAN, research_only=True, ex_post=True,
            automatic_promotion=False, pit_verified=False, interval=60,
            non_subscription="non_subscription" in result, panel_sha256=config["panel_sha256"],
            disclosures_sha256=config["disclosures_sha256"], filing_sha256=config["filing_sha256"],
            continuous=spans[0], windows=spans[1:], groups=groups,
        )
    except (KeyError, TypeError, AttributeError, IndexError, DecimalException) as exc:
        raise ValueError("incomplete transition journal") from exc
