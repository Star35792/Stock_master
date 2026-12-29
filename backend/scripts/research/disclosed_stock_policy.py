"""Frozen daily original-disclosure experiment. No vendor access or historical backfill.

The caller supplies the latest verified, unretracted original available at that
close. This reconstruction does not establish when the local account received it.
All tests use the same existing stock queues, reservation rules and tax ledger.
"""

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal as D, Inexact, localcontext
from hashlib import sha256
from types import MappingProxyType

from scripts.research import (
    main_board_eligibility as scope,
    mixed_cash_orders as orders,
    pure_stock_signals as signals,
)
from scripts.research.audit_pure_stock_financials import ORDINARY

VERSION = "original_annual_disclosures_v2"
PLAN = "20261228-1723-pure-stock-disclosures"
INDUSTRY_PLAN = "20261228-1828-pure-stock-industry-control"
PRIMARY = "exit_v_cash"
SAME_INDUSTRY = "exit_v_same_industry"
PARENT, CASH = "parent_holder_net_profit", "act_cash_flow_net"
_CURRENT = ("revenue", PARENT, "adjusted_parent_profit", CASH)
_INDUSTRIES = sha256("\n".join(sorted(ORDINARY)).encode()).hexdigest()
_ROUTES = {"b": ("income", "exit_daily"), "v": ("value", "exit_value_hold")}
# Minimum evidence level and whether to check for a newly confirmed deterioration.
_STAGES = {
    "industry": (0, False), "coverage": (1, False), "profit": (2, False), "cash": (3, False),
    "deterioration": (3, True), "three_coverage": (4, True), "sustained": (5, True),
}
_RULES = {
    f"exit_{route}_{stage}": (queue, stage, level, sell)
    for route, (queue, _) in _ROUTES.items() for stage, (level, sell) in _STAGES.items()
}
_RULES[SAME_INDUSTRY] = ("value", "same_industry", 2, False)
NAMES = tuple(_RULES)
CONTROLS = tuple(
    pair for route, (_, control) in _ROUTES.items()
    for prefix in (f"exit_{route}_",)
    for pair in (
        (prefix+"industry", control),
        (prefix+"coverage", prefix+"industry"),
        (prefix+"profit", prefix+"coverage"),
        (prefix+"cash", prefix+"profit"),
        (prefix+"cash", prefix+"coverage"),
        (prefix+"deterioration", prefix+"cash"),
        (prefix+"three_coverage", prefix+"deterioration"),
        (prefix+"sustained", prefix+"three_coverage"),
    )
) + ((PRIMARY, SAME_INDUSTRY),)
_DENIED = (
    "incomplete_report", "not_profitable", "cash_shortfall",
    "incomplete_comparisons", "not_sustained",
)
_TESTS = (
    "ordinary_industry",
    "revenue_parent_adjusted_and_operating_cash_present",
    "revenue_parent_and_adjusted_positive",
    "operating_cash_at_least_parent",
    "two_prior_comparable_parent_and_operating_cash_pairs",
    "all_parent_positive_and_three_year_operating_cash_at_least_three_year_parent",
)


def controls():
    return CONTROLS


def contract():
    """Stable JSON values, compatible with the signal contract and its paired controls."""
    rules = {
        name: dict(
            queue=queue, daily=True, entry=stage, sell="deterioration" if sell else "hold",
            ordinary_sha256=_INDUSTRIES, first_use="after_publication_day" if level else None,
            entry_tests=list(_TESTS[:level+1]),
            any_exit_cause=(
                ["nonpositive_parent", "nonpositive_adjusted", "negative_operating_cash"]
                if sell else []
            ),
            prior_source="same_annual_report" if level >= 4 else None,
            research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
        )
        for name, (queue, stage, level, sell) in _RULES.items()
    }
    rules[SAME_INDUSTRY].update(
        plan=INDUSTRY_PLAN, match_counts_from=PRIMARY, rank_within="exit_v_profit",
        quota_before_holdings_or_budget=True, refill=False,
    )
    return rules


def _amount(v):
    if v is not None and (
        not isinstance(v, D) or not v.is_finite()
        or v.adjusted() >= 32 or v.as_tuple().exponent < -2
    ):
        raise ValueError("invalid original annual amount")
    return v


@dataclass(frozen=True, slots=True)
class Observation:
    """One issuer's CNY amounts, including comparisons from this exact document only."""

    symbol: str
    year: int
    day: date
    batch_id: int
    sha256: str
    revenue: D | None
    parent_holder_net_profit: D | None
    adjusted_parent_profit: D | None
    act_cash_flow_net: D | None
    prior: Mapping[int, Mapping[str, D | None]] = field(default_factory=dict)
    level: int = field(init=False, repr=False)

    def __post_init__(self):
        if (
            not isinstance(self.symbol, str) or not scope.ordinary(self.symbol)
            or type(self.year) is not int or not 2016 <= self.year <= 2025
            or type(self.day) is not date or self.day <= date(self.year, 12, 31)
            or type(self.batch_id) is not int or self.batch_id <= 0
            or not isinstance(self.sha256, str) or not re.fullmatch("[0-9a-f]{64}", self.sha256)
            or not isinstance(self.prior, Mapping)
        ):
            raise ValueError("invalid annual disclosure identity")
        for key in _CURRENT:
            _amount(getattr(self, key))
        prior = {}
        for y, values in self.prior.items():
            if (
                type(y) is not int or y not in (self.year-1, self.year-2)
                or not isinstance(values, Mapping)
            ):
                raise ValueError("expected comparable years from a single report")
            prior[y] = MappingProxyType({k: _amount(values.get(k)) for k in (PARENT, CASH)})
        object.__setattr__(self, "prior", MappingProxyType(prior))
        object.__setattr__(self, "level", self._level())

    def _level(self):
        if any(getattr(self, k) is None for k in _CURRENT):
            return 0
        parent, cash = self.parent_holder_net_profit, self.act_cash_flow_net
        if min(self.revenue, parent, self.adjusted_parent_profit) <= 0:
            return 1
        if cash < parent:
            return 2
        if len(self.prior) != 2 or any(None in v.values() for v in self.prior.values()):
            return 3
        if any(v[PARENT] <= 0 for v in self.prior.values()):
            return 4
        with localcontext(prec=48) as ctx:
            ctx.traps[Inexact] = True
            earnings = sum((v[PARENT] for v in self.prior.values()), parent)
            operating = sum((v[CASH] for v in self.prior.values()), cash)
        return 5 if operating >= earnings else 4

    def evidence(self):
        return dict(
            symbol=self.symbol, year=self.year, day=self.day, batch_id=self.batch_id,
            sha256=self.sha256, **{k: getattr(self, k) for k in _CURRENT},
            prior={y: dict(self.prior[y]) for y in sorted(self.prior)},
        )


def _visible(reports, symbol, day):
    item = reports.get(symbol)
    if item is None:
        return None
    if not isinstance(item, Observation) or item.symbol != symbol:
        raise ValueError("unverified or mismatched disclosure")
    if item.day >= day or not (
        item.year == day.year-1 or day.month <= 4 and item.year == day.year-2
    ):
        return None
    return item


def peer_lists(menu):
    """Return the two V lists in original order, before looking at any account or budget."""
    queue = menu.close["value"]
    if len(queue) > orders.rank.KEEP or len({v.symbol for v in queue}) != len(queue):
        raise ValueError("expected a unique top-16 value shortlist")
    profit, cash, quota = [], [], Counter()
    for pick in queue:
        if pick.source != "value":
            raise ValueError("different industry-control source")
        if pick.industry not in ORDINARY:
            continue
        item = _visible(menu.reports, pick.symbol, menu.day)
        if item is None or item.level < 2:
            continue
        profit.append(pick)
        if item.level >= 3:
            cash.append(pick.symbol)
            quota[pick.industry] += 1
    control = []
    for pick in profit:
        if quota[pick.industry]:
            control.append(pick.symbol)
            quota[pick.industry] -= 1
    return tuple(cash), tuple(control)


class Policy(signals.Signals):
    """Only order selection changes. All sells use the original intent and retry ledger."""

    def __init__(self, name):
        queue, stage, level, exits = _RULES[name]
        super().__init__("exit_daily" if queue == "income" else "exit_value_hold")
        self.name, self.stage, self.minimum = name, stage, level
        self.sell = "deterioration" if exits else "hold"
        self.buy_signals, self._buys = [], {}
        self._held_reports = {}

    def _review(self, book, market, menu, checkpoint):
        day, audit = market.day, book.audit
        for s in sorted(book.holdings):
            if s in self.live:
                continue
            industry = market.industry(s)
            if industry not in ORDINARY:
                audit["review_industry_unavailable"] += 1
                continue
            item = _visible(menu.reports, s, day)
            if item is None:
                audit["review_missing_report"] += 1
                continue
            prior = self._held_reports.get(s)
            if item is prior:
                continue
            if prior is not None:
                if (item.year, item.day) < (prior.year, prior.day):
                    audit["review_older_report"] += 1
                    continue
                if (item.year, item.day) == (prior.year, prior.day):
                    if item != prior:
                        raise ValueError("ambiguous disclosure version")
                    continue
            self._held_reports[s] = item
            if not item.level:
                audit["review_incomplete_report"] += 1
                continue
            audit["review_new_report"] += 1
            causes = []
            if item.parent_holder_net_profit <= 0:
                causes.append("nonpositive_parent")
            if item.adjusted_parent_profit <= 0:
                causes.append("nonpositive_adjusted")
            if item.act_cash_flow_net < 0:
                causes.append("negative_operating_cash")
            if causes:
                proof = dict(industry=industry, causes=causes, report=item.evidence())
                self._start(book, day, s, self.sell, proof, checkpoint)

    def _select(self, book, market, menu, equity):
        queue, audit = menu.close[self.queue], book.audit
        if len(queue) > orders.rank.KEEP:
            raise ValueError("expected the frozen top-16 shortlist")
        matched = peer_lists(menu)[1] if self.name == SAME_INDUSTRY else None
        eligible, approved = [], {}
        for rank, pick in enumerate(queue, 1):
            s = pick.symbol
            if s in book.holdings:
                continue
            if pick.source != self.queue or pick.industry != market.industry(s) or s in approved:
                raise ValueError("inconsistent disclosure candidate")
            if pick.industry not in ORDINARY:
                audit["entry_not_ordinary"] += 1
                continue
            item = None
            if self.minimum:
                item = _visible(menu.reports, s, market.day)
                if item is None:
                    audit["entry_missing_report"] += 1
                    continue
                if item.level < self.minimum:
                    audit["entry_"+_DENIED[item.level]] += 1
                    continue
            if matched is not None and s not in matched:
                audit["entry_industry_quota"] += 1
                continue
            approved[s] = rank, pick.industry, item
            eligible.append(pick)
        new = signals._entries(book, market, equity, eligible) if eligible else {}
        for s, target in new.items():
            rank, industry, item = approved[s]
            event = dict(
                symbol=s, signal=market.day, industry=industry, queue=self.queue, rank=rank,
                entry=self.stage, target=target.shares, status="planned",
                report=None if item is None else dict(
                    year=item.year, day=item.day, batch_id=item.batch_id, sha256=item.sha256,
                ),
            )
            self._buys[s] = event, item
            self.buy_signals.append(event)
            audit["buy_signals"] += 1
        return new

    def decide(self, book, market, menu, equity):
        cfg, day, audit = book.setup, market.day, book.audit
        if (
            self.name != cfg.name or day != menu.day or day != book.days[-1]
            or book.tariffs != orders.HUAXIN or self._buys
        ):
            raise ValueError("unmatched disclosure session, account or fee basis")
        age = len(book.days)-1-cfg.offset
        if age < 0:
            return None
        checkpoint = age % cfg.interval == 0
        audit["decisions"] += checkpoint
        audit["signal_closes"] += 1
        audit["entry_closes"] += 1
        if self.sell == "deterioration":
            self._review(book, market, menu, checkpoint)
        new = {}
        if len(book.holdings) < orders.SEATS:
            new = self._select(book, market, menu, equity)
        if not self.live and not new:
            return None
        keep = {
            s: orders.Target(n, orders.SEAT)
            for s, n in book.holdings.items() if s not in self.live
        }
        return {**keep, **new}

    def frozen(self, book, market):
        super().frozen(book, market)
        orders_by_name = {o.symbol: o for o in book.pending if o.quantity > 0}
        if not orders_by_name.keys() <= self._buys.keys():
            raise ValueError("purchase without disclosure decision")
        for s, (event, _) in list(self._buys.items()):
            order = orders_by_name.get(s)
            if order is None:
                event["status"] = "deferred"
                book.audit["buy_deferred"] += 1
                del self._buys[s]
                continue
            if order.signal != event["signal"] or order.quantity > event["target"]:
                raise ValueError("purchase differs from disclosure decision")
            event.update(status="pending", quantity=order.quantity, limit=order.limit)

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        for s in sells:
            self._held_reports.pop(s, None)
        if not self._buys:
            return
        for signal, day, s, n, limit, _, reason in book.log[-len(book.pending):]:
            if n <= 0:
                continue
            event, item = self._buys.pop(s)
            if (signal, n, limit) != (event["signal"], event["quantity"], event["limit"]):
                raise ValueError("unmatched disclosure purchase")
            event.update(execution_day=day, result=reason)
            if s in buys:
                if buys[s] != n:
                    raise ValueError("partial disclosure purchase")
                event["status"] = "filled"
                if self.sell == "deterioration":
                    self._held_reports[s] = item
            else:
                event["status"] = "rejected"
                book.audit["buy_rejects"] += 1
        if self._buys:
            raise ValueError("missing disclosure auction")

    def finish(self, book):
        result = super().finish(book)
        a = book.audit
        if (
            len(self.buy_signals) != a["buy_signals"]
            or len(self._buys) != sum(o.quantity > 0 for o in book.pending)
            or len(self.entries)+a["buy_rejects"]+a["buy_deferred"]+len(self._buys)
            != len(self.buy_signals)
        ):
            raise ValueError("unreconciled disclosure purchases")
        return dict(**result, buy_signals=self.buy_signals)

    def prefix(self):
        """Bind the pre-interruption financial state when a rights path is replayed."""
        return dict(
            live=sorted(self.live), events=self.events, entries=self.entries,
            buy_signals=self.buy_signals,
            held_reports={s: r.evidence() for s, r in self._held_reports.items()},
            pending_reports={
                s: r.evidence() if r is not None else None for s, (_, r) in self._buys.items()
            },
        )
