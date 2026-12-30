"""Review a comparable annual filing only at the first close after its publication."""

import re
from dataclasses import asdict, is_dataclass
from datetime import date

from scripts.research import bank_stock_policy as bank, disclosed_stock_policy as annual
from scripts.research.pure_stock_signals import Signals

ORDINARY = "exit_filing_ordinary"
ORDINARY_CONTROL = "exit_filing_ordinary_profit"
BANK = "exit_filing_bank"
BANK_CONTROL = "exit_filing_bank_profit"
ARMS = (ORDINARY, ORDINARY_CONTROL, BANK, BANK_CONTROL)


def _comparable(item, symbol, sector, previous, day):
    # The producer verifies the original and both columns of that same filing.
    # Both arms require the same identity and complete pair of decision flags.
    return (
        is_dataclass(item)
        and item.symbol == symbol
        and item.sector == sector
        and type(item.day) is date
        and previous <= item.day < day
        and type(item.year) is int
        and 0 < item.year < item.day.year
        and type(item.batch_id) is int
        and item.batch_id > 0
        and isinstance(item.sha256, str)
        and re.fullmatch("[0-9a-f]{64}", item.sha256)
        and type(item.profit_down) is bool
        and type(item.confirmed) is bool
        and (not item.confirmed or item.profit_down)
    )


class _FilingExit(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self.control = name in (ORDINARY_CONTROL, BANK_CONTROL)
        if name in (ORDINARY, ORDINARY_CONTROL):
            self.sector, self.industries = "ordinary", annual.ORDINARY
        else:
            self.sector, self.industries = "bank", bank.BANKS
        self._previous = {}
        self._day = None
        self._used = set()
        self._sold = {}

    def opened(self, book, market, buys, sells, first):
        if not book.pending:
            return super().opened(book, market, buys, sells, first)
        sold = {s: self.live[s] for s in sells}
        start = len(self.entries)
        super().opened(book, market, buys, sells, first)
        self._sold.update(sold)
        for signal, day, symbol, quantity, price in self.entries[start:]:
            # A new holding cannot inherit a prior spell's industry or disclosure.
            self._previous.pop(symbol, None)
            event = self._sold.pop(symbol, None)
            if event is not None:
                event["reentry"] = dict(signal=signal, day=day, quantity=quantity, price=price)
                book.audit["filing_reentries"] += 1

    def decide(self, book, market, menu, equity):
        day, setup = market.day, book.setup
        previous = book.days[-2] if len(book.days) > 1 else None
        if (
            setup.name != self.name
            or day != menu.day
            or day != book.days[-1]
            or previous != self._day
            or (previous is not None and previous >= day)
        ):
            raise ValueError("inconsistent filing account or close sequence")
        current = {
            s: label for s in book.holdings if (label := market.industry(s)) in self.industries
        }
        age = len(book.days) - 1 - setup.offset
        if age >= 0 and previous is not None and menu.filings:
            for symbol in sorted((current.keys() & self._previous.keys()) - self.live.keys()):
                item = menu.filings.get(symbol)
                if not _comparable(item, symbol, self.sector, previous, day):
                    continue
                key = symbol, item.year
                if key in self._used:
                    continue
                book.audit["filing_comparable"] += 1
                if not (item.profit_down if self.control else item.confirmed):
                    continue
                evidence = asdict(item)
                evidence.update(
                    previous_close=previous,
                    previous_industry=self._previous[symbol],
                    current_industry=current[symbol],
                )
                self._start(
                    book,
                    day,
                    symbol,
                    self.name.removeprefix("exit_"),
                    evidence,
                    age % setup.interval == 0,
                )
                self._used.add(key)
        self._previous, self._day = current, day
        return super().decide(book, market, menu, equity)

    def finish(self, book):
        journal = super().finish(book)
        if (
            len(self._used) != len(self.events)
            or self._sold.keys() & book.holdings.keys()
            or len(self._sold) + book.audit["filing_reentries"] != book.audit["exit_fills"]
        ):
            raise ValueError("unreconciled filing exits or reentries")
        return journal


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown filing exit policy")
    return _FilingExit(name)
