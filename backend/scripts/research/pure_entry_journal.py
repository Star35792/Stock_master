"""Offline entry-intent, actual-lot and paired reset audit. No market access."""

from collections import Counter, defaultdict
from decimal import Context, Decimal as D, DecimalException, localcontext
from statistics import mean, median

from scripts.research import (
    disclosed_stock_journal as annual,
    pure_entry_portfolio as policy,
    pure_stock_journal as base,
    replay_pure_entry as replay,
)

VERSION = "pure_entry_journal_v1"
require, number, count = base._require, base._number, base._count
CASES = replay.timing.CASES
RULES = policy.contract()
WAIT, NOW, CONFIRM = policy.PRIMARY, policy.NOW, policy.CONFIRM
CAPITAL = replay.timing.CAPITAL


def _source_check(raw, result, proof):
    """Match two independent outputs, not just self-reported archive hashes."""
    cfg = result["rules"]
    witnesses = cfg["filing_provenance"]
    a = {k: v for k, v in witnesses.items() if k != "bank"}
    b = witnesses["bank"]
    replay.timing._source(a, b)
    reports = cfg["disclosures"]
    original = {k: v for k, v in reports.items() if k not in ("bank", "arrivals")}
    origins = {}
    clocks = {}
    for route, plan, observations, sources in (
        ("ordinary", replay.annual.PLAN, original, a),
        ("bank", replay.banks.PLAN, reports["bank"], b),
    ):
        origins[route] = dict(
            plan=plan, rules_sha256=cfg[route+"_rules_sha256"],
            observations_sha256=replay.digest(observations), filing_sha256=replay.digest(sources),
            documents=observations["documents"],
        )
        clocks[route] = replay.timing._clock(dict(filing_provenance=sources))
    expected = dict(
        panel_sha256=cfg["panel_sha256"], calendar_sha256=reports["calendar"], **origins,
    )
    require(
        raw["plan"] == replay.timing.PLAN and raw["version"] == replay.timing.VERSION
        and replay.digest(raw["events"]) == raw["events_sha256"] == proof["events_sha256"]
        and replay.digest(raw["records"]) == raw["records_sha256"]
        and raw["sources"] == expected and raw["clocks"] == clocks
        and raw["market_sha256"] == replay.digest(result["data"]) == base.report.panel.INPUT_SHA
        and raw["issuer_sha256"] == result["issuer"]["sha256"] == replay.study.PRICE_PROOF
        and raw["book_version"] == result["book_version"] == base.ledger.VERSION
        and raw["fill_version"] == result["fill_version"] == base.orders.VERSION
        and raw["tariffs"] == result["costs"]
        and base.report.paired._digest(raw["tariffs"]) == base.report.paired.PERSONAL_FEES
        and raw["wait"] == replay.timing.WAIT and raw["horizon"] == replay.timing.HORIZON
        and number(raw["capital"]) == number(raw["idle_cash"]) == CAPITAL
        and number(raw["seat"]) == replay.timing.SEAT
        and all(raw[k] is v for k, v in replay.timing.peers.FLAGS.items()),
        "different single-seat event cohort or market, issuer, fees, ledger or source proof",
    )


def _ledger_change(detail, event, index, menu):
    if detail is None:
        return None
    require(isinstance(detail, dict), "invalid industry veto")
    current = replay.timing._industry(detail.get("observed"))
    require(
        current is not None and current != event.first.industry
        and event.details["index"] < index == menu.index
        and detail == dict(
            source="market.industry", day=str(menu.day),
            previous=event.first.industry, observed=current,
        ), "missing or changed daily industry evidence",
    )
    return index, current


def _decisions(raw, menus):
    from types import SimpleNamespace

    days = list(menus)
    ordered = {str(d): i for i, d in enumerate(days)}
    expected = [i for i, e in enumerate(raw["events"]) if e["through"]]
    facts = {}
    for i, row in zip(expected, raw["records"], strict=True):
        require(row["event_index"] == i, "missing single-seat decision")
        e = raw["events"][i]
        start, symbol = e["index"], e["symbol"]
        arrival = next(
            (m for m in menus[days[start]].arrivals if m.details["symbol"] == symbol), None,
        )
        require(
            arrival is not None and arrival.details == {k: e[k] for k in replay.KNOWN}
            and e["through"] == str(days[start+replay.timing.HORIZON]),
            "different single-seat arrival or horizon",
        )
        actions, previous = {}, start-1
        for stamp, kind in row["actions"]:
            require(
                stamp in ordered and previous < ordered[stamp] <= start+replay.timing.HORIZON
                and isinstance(kind, str) and kind.strip(), "bad single-seat action sequence",
            )
            actions[stamp], previous = kind, ordered[stamp]
        decision = row["decision"]
        when, route = decision["index"], e["route"]
        require(
            type(when) is int and start <= when <= start+replay.timing.WAIT,
            "out-of-window single-seat terminal decision",
        )
        change = _ledger_change(
            decision.get("ledger_change"), arrival, when, menus[days[when]],
        )
        first = None
        for idx in range(start, start+replay.timing.WAIT+1):
            menu = menus[days[idx]]
            action = actions.get(str(menu.day))
            first = replay.timing._check(
                e, arrival.first, getattr(menu, route), menu.ranks[route], idx,
                action=SimpleNamespace(kind=action) if action else None,
                ledger_industry=change[1] if change and change[0] == idx else None,
            )
            if first is not None:
                break
        require(decision == first, "different first single-seat decision, industry or action")
        facts[start, symbol] = actions, change
    return facts


def _witness(counterfactual, proof, *, result=None, menus=None):
    if counterfactual is None:
        return {}
    require(result is not None and menus is not None, "missing trusted entry context")
    _source_check(counterfactual, result, proof)
    return _decisions(counterfactual, menus)


class _Period(base._Period):
    def __init__(self, days, menus, witness=None):
        super().__init__(days, menus)
        self.menus = [menus[day] for day in days]
        self.start = self.menus[0].index
        self.events = {
            (menu.index, event.details["symbol"]): event
            for menu in self.menus for event in menu.arrivals
        }
        self.witness = witness or {}
        self.answers, self.confirmed, self.checked = {}, {}, {}

    def answer(self, key, name, action, change=None):
        """Audit through the first decision only. Current-day veto precedes either signal."""
        t, s = key
        bound = key, name, action, change
        if bound in self.answers:
            return self.answers[bound]
        event = self.events[key]
        result = None
        for i in range(t-self.start, len(self.days)):
            menu = self.menus[i]
            stamp = str(menu.day)
            if name != NOW:
                if key in self.witness:
                    actions, recorded = self.witness[key]
                    kind = actions.get(stamp)
                    if kind is not None:
                        require(action == (menu.index, kind), "different issuer action")
                    else:
                        require(action is None or menu.index != action[0], "invented issuer action")
                    if recorded and recorded[0] == menu.index:
                        require(recorded == change, "different ledger industry veto")
                    else:
                        require(
                            change is None or menu.index != change[0], "invented industry veto",
                        )
                if action and menu.index == action[0]:
                    result = menu.index, "action", None
                    break
            status, rank, detail = policy.decision(
                name, event, menu, None,
                ledger_industry=change[1] if change and change[0] == menu.index else None,
            )
            if change and change[0] == menu.index:
                require(detail is not None, "unexplained daily industry veto")
            if status is not None:
                result = menu.index, status, rank
                break
        require(
            self.confirmed.setdefault((key, name), (result, action, change))
            == (result, action, change),
            "account-dependent arrival or trigger",
        )
        self.answers[bound] = result
        return result


def _opportunities(row, period, journal):
    name = row["name"]
    start = period.start+row["offset"]
    expected = {k for k in period.events if k[0] >= start}
    seen, reached, reasons, status = set(), defaultdict(list), Counter(), {}
    for t, s, when, outcome, rank, label in journal["decisions"]:
        key = t, s
        require(
            key in expected and key not in seen and type(when) is int
            and t <= when <= period.start+period.last, "unexpected arrival or decision",
        )
        action = change = None
        if outcome == "action":
            require(name != NOW and isinstance(label, str) and label, "incomplete action")
            action = when, label
        elif outcome == "changed_industry":
            change = _ledger_change(
                label, period.events[key], when, period.menus[when-period.start],
            )
        require(
            period.answer(key, name, action, change) == (when, outcome, rank),
            "changed entry clock",
        )
        reasons[outcome] += 1
        if rank is None:
            require(action is not None or change is not None or label is None, "untriggered order")
            status[key] = outcome
        else:
            require(
                type(rank) is int and label in (
                    "held", "full", "cash", "no_limit", "industry", "lot", "selected",
                ), "invalid funding decision",
            )
            reached[when-period.start].append((rank, s, key, label))
            reasons[label] += 1
            status[key] = label
        seen.add(key)
    for t, s in journal["observing"]:
        key = t, s
        require(
            key in expected and key not in seen and period.answer(key, name, None) is None,
            "expired or invented pending watch",
        )
        seen.add(key)
        reasons["observing"] += 1
        status[key] = "observing"
    require(
        seen == expected and count(row["audit"], "arrival_events") == len(expected),
        "lost or recycled issuer-year",
    )
    reasons["received"] = len(seen)
    return reached, reasons, status


def _intent(buy, item, pick, rank, order, key, period, i, name):
    n = buy["target"]
    require(
        buy["arrival"] == key[0] and buy["symbol"] == key[1] and buy["candidate_rank"] == rank
        and buy["rank"] == order and buy["queue"] == pick.source
        and buy["industry"] == pick.industry and buy["entry"] == RULES[name]["entry"]
        and buy["report"] == annual._reference(item)
        and type(n) is int and 0 < n <= base.orders.MAX_ORDER and not n % base.orders.LOT,
        "changed purchase, ranking or disclosure",
    )
    status = buy["status"]
    if status == "deferred":
        require("quantity" not in buy and "limit" not in buy, "deferred order frozen")
        return
    q = buy["quantity"]
    require(
        type(q) is int and 0 < q <= n and q % base.orders.LOT == 0
        and base.orders.asset(key[1]).valid_price(number(buy["limit"])),
        "invalid frozen entry",
    )
    if status == "pending":
        require(i == period.last and "execution_day" not in buy, "stale pending purchase")
        return
    require(
        status in ("filled", "rejected") and period.at(buy["execution_day"]) == i+1
        and buy["result"] in (base._FILLED if status == "filled" else annual._BUY_REJECT),
        "invalid execution or rejection",
    )


def _inventory(row, period, buys, reached, status, inventory):
    held, firms, stocks = {}, {}, {}
    position_days = 0
    for i in sorted(reached.keys() | buys.keys()):
        today = reached.get(i, [])
        require(today == sorted(today), "changed joint ranking")
        actual = iter(buys.get(i, ()))
        for order, (rank, s, key, label) in enumerate(today, 1):
            require(
                (s in held) == (label == "held")
                and (s in held or (label == "full") == (len(held) == base.orders.SEATS)),
                "incorrect seat denial",
            )
            if label != "selected":
                continue
            buy = next(actual, None)
            require(buy is not None, "missing buy decision")
            pick, item = policy._ranked(period.menus[i], period.events[key], rank)
            _intent(buy, item, pick, rank, order, key, period, i, row["name"])
            status[key] = buy["status"]
            # Reserve this close's seats before any auction rejection is known.
            held[s] = key
            if buy["status"] == "filled":
                firms[s] = key
                position_days += period.last-i
        require(next(actual, None) is None, "candidate without trigger")
        held = firms.copy()
    require(
        firms.keys() == inventory.keys() and count(row["audit"], "holding_days") == position_days
        and base.costs.holdings_sha256({s: v[0] for s, v in inventory.items()})
        == row["holdings_sha256"], "different terminal holdings or position days",
    )
    if "trace" in row:
        require(
            {s: v[:2] for s, v in inventory.items()} == row["trace"]["holdings"],
            "different terminal marks",
        )
    for signal, stamp, s, n, price in row["journal"]["entries"]:
        shares, mark, dividends = inventory[s]
        require(
            s in firms and firms[s] not in stocks and type(shares) is int and shares >= n
            and (shares == n or row["grants"]) and number(dividends) >= 0 and number(mark) > 0,
            "invalid single-lot economics",
        )
        q = base.orders.quote(
            row["stress"], s, period.days[period.at(stamp)], "buy", number(price), n,
            tariffs=base.orders.HUAXIN,
        )
        gain = shares*number(mark)+number(dividends)+q.cash_change
        stocks[firms[s]] = dict(
            pnl=gain, per_principal=gain/q.amount, paid=number(dividends),
            unit=-q.cash_change/n, days=period.last-period.at(signal),
        )
    require(
        len(stocks) == len(firms)
        and sum(v["pnl"] for v in stocks.values()) == number(row["stock_pnl"])
        and sum(v["paid"] for v in stocks.values()) == number(row["stock_gross"])
        and number(row["tax"]) == 0, "per-stock attribution does not match account",
    )
    return stocks


def _account(row, period):
    if row["name"] not in RULES:
        return base._account(row, period), {}
    saved = row["journal"]
    extras = ("observing", "decisions", "inventory")
    journal = {k: v for k, v in saved.items() if k not in extras}
    info = {}

    def verify(account, clock, entries, exits, sales, sell_rejects):
        require(not exits and not sales, "unauthorized entry portfolio sale")
        buys, activity, rejected = annual._orders(account, clock, entries, exits, sell_rejects)
        reached, reasons, status = _opportunities(row, period, saved)
        stocks = _inventory(row, period, buys, reached, status, saved["inventory"])
        info.update(decisions=reasons, buys=activity, rejections=rejected)
        if row["interval"] == 60:
            key = row["name"], row["supplemental"], row["stress"], row["offset"]
            period.checked[key] = row, stocks, status

    return base._account(dict(row, journal=journal), period, disclosure=verify), info


def _layer(period, rows, supplemental, stress):
    result = base._layer(
        period, [(row, data[0] if data else None) for row, data in rows], supplemental, stress,
    )
    if rows[0][0]["name"] in RULES:
        for key in ("decisions", "buys", "rejections"):
            totals = Counter()
            for _, data in rows:
                if data:
                    totals.update(data[1][key])
            result[key] = dict(totals)
    return result


def _attribution(pairs):
    """Keep cash-only and one-leg events in account deltas. Matched lots are conditional."""
    delta, values, groups, effects, reasons = [], defaultdict(list), Counter(), Counter(), Counter()
    unique = set()
    for (a, left, status), (b, right, other) in pairs:
        require(status.keys() == other.keys(), "different paired arrivals")
        change = D(0)
        for key in sorted(status):
            if key in left and key in right:
                group = "both"
                unique.add(key)
                x, y = left[key], right[key]
                values["unit_saving"].append(y["unit"]-x["unit"])
                values["per_principal"].append(x["per_principal"]-y["per_principal"])
                values["days_less"].append(y["days"]-x["days"])
                values["dividends"].append(x["paid"]-y["paid"])
            elif key in left:
                group = "wait_only"
            elif key in right:
                group = "control_only"
            else:
                group = "neither"
            diff = left.get(key, {}).get("pnl", 0)-right.get(key, {}).get("pnl", 0)
            change += diff
            groups[group] += 1
            effects[group] += diff
            reasons[status[key]+"/"+other[key]] += 1
        require(change == number(a["stock_pnl"])-number(b["stock_pnl"]), "missing lot P&L")
        delta.append(change/CAPITAL)
    return dict(
        pairs=len(pairs), median_net=median(delta) if delta else None,
        mean_net=mean(delta) if delta else None, positive=sum(v > 0 for v in delta),
        fills=dict(groups), outcomes=dict(sorted(reasons.items())),
        unique_double_events=len(unique),
        contribution_to_mean_net={k: v/(CAPITAL*len(pairs)) for k, v in effects.items()},
        double_fill_means={k: mean(v) for k, v in values.items()},
    )


def _joint(period):
    starts = [
        offset for offset in base.pairs.OFFSETS
        if all(
            (name, extra, stress, offset) in period.checked
            for name in policy.NAMES for extra, stress in CASES.values()
        )
    ]
    summaries = {}
    for case, (extra, stress) in CASES.items():
        summaries[case] = {
            control: _attribution([
                (period.checked[WAIT, extra, stress, offset],
                 period.checked[control, extra, stress, offset])
                for offset in starts
            ]) for control in (NOW, CONFIRM)
        }
    return dict(
        offsets=starts, count=len(starts), sufficient=len(starts) >= 11, by_case=summaries,
    )


def _resets(windows):
    require(len(windows) == 6, "expected six original reset accounts")
    missing = [i+1 for i, v in enumerate(windows) if not v["joint"]["sufficient"]]
    if missing:
        return dict(status="insufficient", insufficient=missing, passed=False)
    results = {}
    jointly_positive = set(range(1, 7))
    for case in CASES:
        values = {
            control: [v["joint"]["by_case"][case][control]["median_net"] for v in windows]
            for control in (NOW, CONFIRM)
        }
        won = [i+1 for i in range(6) if min(values[NOW][i], values[CONFIRM][i]) > 0]
        jointly_positive.intersection_update(won)
        leave = {
            key: [mean(v[:i]+v[i+1:]) for i in range(6)] for key, v in values.items()
        }
        results[case] = dict(
            by_reset=values, means={k: mean(v) for k, v in values.items()}, positive=won,
            leave_one_out=leave, passed=len(won) >= 4 and all(min(v) > 0 for v in leave.values()),
        )
    return dict(
        status="measured", passed=all(v["passed"] for v in results.values()),
        by_case=results, jointly_positive=sorted(jointly_positive),
        continuous_gate_separate=True,
    )


def audit(result, menus, *, counterfactual=None):
    """Verify every complete replay. Optionally recheck actions on mature events from 2112."""
    try:
        base.report._contract(result)
        base.report.paired._check(result, WAIT, base.report.BASE, 60, schedule="huaxin")
        days, config = tuple(menus), result["rules"]
        panel = base.selection.evidence(days, {day: menus[day].close for day in days})
        proof = replay.evidence(menus)
        expected = replay.rules(
            replay.base.rules(panel, config["legacy_checks"]), proof, config["filing_provenance"],
        )
        require(
            result["version"] == replay.SOURCE and len(days) == 1440
            and replay.digest(expected) == replay.digest(config), "different entry sources",
        )
        witness = _witness(counterfactual, proof["arrivals"], result=result, menus=menus)
        windows = [result["continuous"], *result["windows"]]
        base.report._check_scenario(windows, result.get("non_subscription"))
        daily = ("exit_daily", *policy.NAMES)
        spans, groups = [], {}
        with localcontext(Context(prec=56)):
            for i, window in enumerate(windows):
                period = _Period(days if i == 0 else days[(i-1)*240:i*240], menus, witness)
                record, layers = base._window(
                    window, period, result["names"], ("exit_hold", *daily), not i,
                    account=_account, layer=_layer, daily=daily,
                )
                record["joint"] = _joint(period)
                spans.append(record)
                if not i:
                    groups = layers
            resets = _resets(spans[1:])
        return dict(
            version=VERSION, plan=policy.PLAN, research_only=True, ex_post=True,
            automatic_promotion=False, pit_verified=False, interval=60,
            non_subscription="non_subscription" in result, panel_sha256=config["panel_sha256"],
            disclosures_sha256=config["disclosures_sha256"], filing_sha256=config["filing_sha256"],
            events_sha256=proof["arrivals"]["events_sha256"], action_witnesses=len(witness),
            continuous=spans[0], windows=spans[1:], groups=groups, resets=resets,
        )
    except (KeyError, TypeError, AttributeError, IndexError, DecimalException) as exc:
        raise ValueError("incomplete entry journal or evidence") from exc
