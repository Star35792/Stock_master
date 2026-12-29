"""Frozen B daily bank screens. No raw access, vintage inference or external pricing."""

import re
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal as D

from scripts.research import (
    disclosed_stock_policy as annual,
    main_board_eligibility as scope,
    mixed_cash_orders as orders,
    pure_stock_signals as signals,
)

VERSION = "original_bank_disclosures_v1"
PLAN = "20261228-1842-bank-stock-quality"
BANKS = frozenset(("银行Ⅱ", "申万-4801"))
PRIMARY = "exit_bank_quality"
PEER = "exit_bank_peer"
EXIT = "exit_bank_deterioration"
_STAGES = {
    "coverage": 1, "profit": 2, "quality": 3, "peer": 2, "deterioration": 3,
}
_RULES = {"exit_bank_"+stage: (stage, level) for stage, level in _STAGES.items()}
NAMES = tuple(_RULES)
CONTROLS = (
    ("exit_bank_coverage", "exit_daily"),
    ("exit_bank_profit", "exit_bank_coverage"),
    (PRIMARY, "exit_bank_coverage"), (PRIMARY, "exit_bank_profit"),
    (PRIMARY, PEER), (PEER, "exit_bank_profit"), (EXIT, PRIMARY),
)
_TESTS = (
    "same_group_report_two_profits_two_npl_rates_two_provision_coverage_rates",
    "positive_parent_profits_non_decreasing",
    "npl_not_up_and_provision_coverage_not_down",
)
_DENIED = ("incomplete_report", "profit_decline", "quality_decline")
_CAUSES = ("nonpositive_parent", "npl_up_and_coverage_down")


def contract():
    rules = {
        name: dict(
            queue="income", daily=True, entry=stage,
            sell="deterioration" if name == EXIT else "hold",
            bank_labels=sorted(BANKS), non_bank="retain_original_order",
            first_use="after_publication_day", bank_entry_tests=list(_TESTS[:level]),
            any_exit_cause=list(_CAUSES) if name == EXIT else [],
            require_new_fiscal_year=name == EXIT, ratio_unit="percentage_points",
            research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
        )
        for name, (stage, level) in _RULES.items()
    }
    rules[PEER].update(
        match_counts_from=PRIMARY, rank_within="exit_bank_profit",
        combined_bank_quota=True, quota_before_holdings_or_budget=True, refill=False,
    )
    return rules


def _amount(value):
    # The bank parser accepts up to four printed decimal places. Exact conversion
    # from ten-thousands can retain trailing zeroes even on a whole-yuan result.
    if isinstance(value, D) and value.is_finite() and value.adjusted() < 32:
        _, digits, exponent = value.as_tuple()
        if -4 <= exponent < -2 and not any(digits[exponent+2:]):
            return value
    return annual._amount(value)


@dataclass(frozen=True, slots=True)
class Observation:
    """Six group measures from one identity-verified original. Rates use printed percent units."""

    symbol: str
    year: int
    day: date
    batch_id: int
    sha256: str
    parent_holder_net_profit: D | None
    prior_parent_holder_net_profit: D | None
    npl_ratio: D | None
    prior_npl_ratio: D | None
    provision_coverage_ratio: D | None
    prior_provision_coverage_ratio: D | None
    level: int = field(init=False, repr=False)

    def __post_init__(self):
        if (
            not isinstance(self.symbol, str) or not scope.ordinary(self.symbol)
            or type(self.year) is not int or not 2016 <= self.year <= 2025
            or type(self.day) is not date or self.day <= date(self.year, 12, 31)
            or type(self.batch_id) is not int or self.batch_id <= 0
            or not isinstance(self.sha256, str) or not re.fullmatch("[0-9a-f]{64}", self.sha256)
        ):
            raise ValueError("invalid bank disclosure identity")
        profit = _amount(self.parent_holder_net_profit)
        prior = _amount(self.prior_parent_holder_net_profit)
        npl = self.npl_ratio, self.prior_npl_ratio
        coverage = self.provision_coverage_ratio, self.prior_provision_coverage_ratio
        for v in (*npl, *coverage):
            if v is not None and (
                not isinstance(v, D) or not v.is_finite() or v < 0
                or v.adjusted() >= 32 or v.as_tuple().exponent < -12
            ):
                raise ValueError("invalid printed bank percentage")
        if any(v is not None and v > 100 for v in npl):
            raise ValueError("nonperforming loan ratio above 100 percent")
        if None in (profit, prior, *npl, *coverage):
            level = 0
        elif prior <= 0 or profit < prior:
            level = 1
        elif npl[0] > npl[1] or coverage[0] < coverage[1]:
            level = 2
        else:
            level = 3
        object.__setattr__(self, "level", level)

    def evidence(self):
        evidence = asdict(self)
        del evidence["level"]
        return evidence


def _reference(item):
    if item is None:
        return None
    return dict(year=item.year, day=item.day, batch_id=item.batch_id, sha256=item.sha256)


def visible(menu, symbol):
    item = menu.reports.get(symbol)
    if item is None:
        return None
    if not isinstance(item, Observation) or item.symbol != symbol:
        raise ValueError("unverified or mismatched bank disclosure")
    day = menu.day
    if item.day >= day or not (
        item.year == day.year-1 or day.month <= 4 and item.year == day.year-2
    ):
        return None
    return item


def bank_lists(menu):
    """Compute one combined bank quota before seat, order, lot and cash constraints."""
    profit, quality = [], []
    for pick in menu.close["income"]:
        if pick.industry in BANKS and (item := visible(menu, pick.symbol)) is not None:
            if item.level >= 2:
                profit.append(pick.symbol)
            if item.level == 3:
                quality.append(pick.symbol)
    return tuple(quality), tuple(profit[:len(quality)])


class Policy(annual.Policy):
    """Use the same vacancy, reservation, retry and auction accounting as the B controls."""

    def __init__(self, name):
        stage, level = _RULES[name]
        super().__init__("exit_b_deterioration" if name == EXIT else "exit_b_industry")
        self.name, self.stage, self.minimum = name, stage, level
        self._industries, self.changes = {}, []

    def _select(self, book, market, menu, equity):
        queue, audit = menu.close["income"], book.audit
        if len(queue) > orders.rank.KEEP or len({p.symbol for p in queue}) != len(queue):
            raise ValueError("expected a unique top-16 B shortlist")
        matched = bank_lists(menu)[1] if self.name == PEER else None
        eligible, approved = [], {}
        for rank, pick in enumerate(queue, 1):
            s = pick.symbol
            if s in book.holdings:
                continue
            if pick.source != "income" or pick.industry != market.industry(s):
                raise ValueError("different B candidate or industry")
            item = None
            if pick.industry in BANKS:
                item = visible(menu, s)
                if item is None:
                    audit["entry_missing_report"] += 1
                    continue
                if item.level < self.minimum:
                    audit["entry_"+_DENIED[item.level]] += 1
                    continue
                if matched is not None and s not in matched:
                    audit["entry_bank_quota"] += 1
                    continue
            approved[s] = rank, pick.industry, item
            eligible.append(pick)
        new = signals._entries(book, market, equity, eligible) if eligible else {}
        for s, target in new.items():
            rank, industry, item = approved[s]
            event = dict(
                symbol=s, signal=market.day, industry=industry, queue=self.queue, rank=rank,
                entry=self.stage, target=target.shares, status="planned", report=_reference(item),
            )
            self._buys[s] = event, item
            self.buy_signals.append(event)
            audit["buy_signals"] += 1
        return new

    def opened(self, book, market, buys, sells, first):
        if self.name == EXIT:
            for s in buys:
                self._industries[s] = self._buys[s][0]["industry"]
            for s in sells:
                self._industries.pop(s)
        super().opened(book, market, buys, sells, first)
        for s in buys:
            if self._held_reports.get(s) is None:
                self._held_reports.pop(s, None)

    def _review(self, book, market, menu, checkpoint):
        for s in sorted(book.holdings):
            if s in self.live:
                continue
            industry = market.industry(s)
            if industry != self._industries.get(s):
                self.changes.append((market.day, s, industry))
                self._industries[s] = industry
            if industry not in BANKS:
                book.audit["review_not_bank"] += 1
                continue
            item = visible(menu, s)
            if item is None or not item.level:
                book.audit["review_missing_or_incomplete"] += 1
                continue
            prior = self._held_reports.get(s)
            if prior is None:
                # A share acquired outside the bank group first needs a valid reference.
                self._held_reports[s] = item
                book.audit["review_first_reference"] += 1
                continue
            if item.year <= prior.year:
                book.audit["review_no_new_year"] += 1
                continue
            self._held_reports[s] = item
            book.audit["review_new_year"] += 1
            causes = []
            if item.parent_holder_net_profit <= 0:
                causes.append(_CAUSES[0])
            if (
                item.npl_ratio > item.prior_npl_ratio
                and item.provision_coverage_ratio < item.prior_provision_coverage_ratio
            ):
                causes.append(_CAUSES[1])
            if causes:
                evidence = dict(
                    industry=industry, causes=causes, previous=_reference(prior),
                    report=item.evidence(),
                )
                self._start(book, market.day, s, self.sell, evidence, checkpoint)

    def prefix(self):
        return dict(super().prefix(), industries=self._industries, industry_changes=self.changes)

    def finish(self, book):
        return dict(super().finish(book), industry_changes=self.changes)
