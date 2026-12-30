"""Offline, one-at-a-time diagnostics for ordinary annual-report exits."""

from fractions import Fraction
from types import SimpleNamespace

from app.strategies.income_filings import Change
from scripts.research import (
    disclosed_stock_policy as annual,
    income_filing_entry as entry,
    income_filing_exit as exits,
)

VARIANTS = ("material", "consecutive", "reentry", "omit21", "omit22", "omit_both")


def _original(panel, day, item):
    """Check both comparison columns before using anything else from this edition."""
    daily = panel.get(day)
    if daily is None or daily.day != day or not isinstance(item, Change):
        return None
    report = annual._visible(daily.reports, item.symbol, day)
    if report is None or not report.level:
        return None
    prior = report.prior.get(report.year - 1, {})
    if (
        (report.day, report.year, report.batch_id, report.sha256)
        != (item.day, item.year, item.batch_id, item.sha256)
        or report.parent_holder_net_profit != item.profit
        or report.act_cash_flow_net != item.cash
        or prior.get(annual.PARENT) != item.prior_profit
        or prior.get(annual.CASH) != item.prior_cash
    ):
        return None
    return report


class _Diagnostic(exits._FilingExit):
    def __init__(self, variant, panel):
        super().__init__(exits.ORDINARY)
        self.variant, self.panel = variant, panel

    def _allow(self, book, day, item, seconds):
        report = _original(self.panel, day, item)
        if report is None:
            raise ValueError("unmatched ordinary exit filing")
        if self.variant == "material":
            return Fraction(item.profit) * 100 < Fraction(item.prior_profit) * 95
        if self.variant == "consecutive":
            second = report.prior.get(item.year - 2, {}).get(annual.PARENT)
            if second is None:
                book.audit["missing_second_prior"] += 1
                return False
            if item.prior_profit >= second:
                return False
            seconds[item.symbol] = second
        # Ex-post attribution only. Neither mask participates in the other diagnostics.
        if item.symbol == "600900.SH":
            if item.year == 2021 and self.variant in ("omit21", "omit_both"):
                return False
            if item.year == 2022 and self.variant in ("omit22", "omit_both"):
                return False
        return True

    def _can_buy(self, market, menu, pick):
        sale = self._sold.get(pick.symbol)
        if sale is None:
            return True
        item = menu.filings.get(pick.symbol)
        return (
            isinstance(item, Change)
            and entry._usable(item, pick.symbol, menu.day, self.sector)
            and item.year > sale["evidence"]["year"]
            and not item.confirmed
            and pick.industry in self.industries
            and market.industry(pick.symbol) == pick.industry
            and _original(self.panel, menu.day, item) is not None
        )

    def decide(self, book, market, menu, equity):
        day, previous = market.day, self._day
        skipped, seconds = set(), {}
        if previous is not None and len(book.days) > book.setup.offset and menu.filings:
            for symbol in self._previous:
                if symbol not in book.holdings or symbol in self.live:
                    continue
                item = menu.filings.get(symbol)
                if (
                    exits._comparable(item, symbol, self.sector, previous, day)
                    and item.confirmed
                    and (symbol, item.year) not in self._used
                    and market.industry(symbol) in self.industries
                    and not self._allow(book, day, item, seconds)
                ):
                    skipped.add(symbol)

        # Restrict only the current account's view. The OS state machine still owns
        # the publication clock, intents, retries, executions and actual reentries.
        close, filings = menu.close, menu.filings
        if skipped:
            filings = {s: row for s, row in filings.items() if s not in skipped}
            book.audit["filing_comparable"] += len(skipped)
        if self.variant == "reentry" and self._sold and len(book.holdings) < self.budget.seats:
            close = {"income": tuple(p for p in close["income"] if self._can_buy(market, menu, p))}
        if skipped or close is not menu.close:
            menu = SimpleNamespace(day=menu.day, close=close, filings=filings)
        plan = super().decide(book, market, menu, equity)
        for symbol, second in seconds.items():
            self.live[symbol]["evidence"]["second_prior_profit"] = second
        return plan


def policy(variant, ordinary_panel):
    if variant not in VARIANTS:
        raise ValueError("unknown annual exit diagnostic")
    return _Diagnostic(variant, ordinary_panel)
