"""Independent entry and exit tests on H's as-of price/volume observations."""

from types import SimpleNamespace

from app.factors.price_volume_structure import Structure
from scripts.research.mixed_candidate_queue import KEEP, Pick
from scripts.research.pure_stock_signals import Signals

PULLBACK = "income_pullback"
WINDOW = "income_structure_window"
MATCHED = "income_pullback_count"
BREAKOUT = "income_volume_breakout"
SELL = "exit_confirmed_stall"
STALL = "exit_volume_stall"
ENTRY = (PULLBACK, WINDOW, MATCHED, BREAKOUT)
EXIT = (SELL, STALL)
ARMS = ENTRY + EXIT


def _row(rows, symbol):
    # An unavailable window is explicit. All current and previous H names must be tracked.
    if symbol not in rows:
        raise ValueError("missing tracked structure symbol")
    item = rows[symbol]
    if item is not None and not isinstance(item, Structure):
        raise ValueError("invalid structure observation")
    return item


def queues(close, rows) -> dict[str, tuple[Pick, ...]]:
    """Filter the ordered H list before any account, seat, or lot checks."""
    original = close["income"]
    if (
        len(original) > KEEP
        or len({p.symbol for p in original}) != len(original)
        or any(p.source != "income" for p in original)
    ):
        raise ValueError("expected a unique H shortlist")
    available, pullbacks, breakouts = [], [], []
    for pick in original:
        item = _row(rows, pick.symbol)
        if item is None:
            continue
        available.append(pick)
        if item.signed_r2_20 > 0 and (item.quiet_pullback or item.breakout_retest_5):
            pullbacks.append(pick)
        if item.volume_breakout_20:
            breakouts.append(pick)
    return {
        PULLBACK: tuple(pullbacks),
        WINDOW: tuple(available),
        MATCHED: tuple(available[: len(pullbacks)]),
        BREAKOUT: tuple(breakouts),
    }


def _confirmed(item: Structure):
    # Compare the rounded observation exactly, even in a low-precision decimal context.
    n, d = item.close_location.as_integer_ratio()
    return item.signed_r2_20 < 0 and item.trend_deviation_20 < 0 and 3 * n <= d


class _Retracement(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self._sold = set()

    def _exits(self, book, day, rows, checkpoint):
        for symbol in sorted(book.holdings):
            if symbol in self.live:
                continue
            item = _row(rows, symbol)
            if item is None:
                book.audit["structure_missing"] += 1
                continue
            book.audit["structure_observed"] += 1
            if not item.high_volume_stall:
                continue
            book.audit["structure_stalls"] += 1
            proof = dict(high_volume_stall=True)
            if self.name == SELL:
                if not _confirmed(item):
                    continue
                proof.update(
                    signed_r2_20=item.signed_r2_20,
                    trend_deviation_20=item.trend_deviation_20,
                    close_location=item.close_location,
                )
            self._start(book, day, symbol, self.name.removeprefix("exit_"), proof, checkpoint)

    def decide(self, book, market, menu, equity):
        day, cfg = market.day, book.setup
        if (
            cfg.name != self.name
            or day != menu.day
            or day != menu.structure.day
            or day != book.days[-1]
        ):
            raise ValueError("inconsistent structure close or account")
        age = len(book.days) - 1 - cfg.offset
        if age >= 0:
            rows = menu.structure.rows
            if self.name in EXIT:
                self._exits(book, day, rows, age % cfg.interval == 0)
            elif len(book.holdings) < self.budget.seats:
                picks = queues(menu.close, rows)[self.name]
                menu = SimpleNamespace(day=day, close={"income": picks})
        return super().decide(book, market, menu, equity)

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        if sells:
            self._sold.update(sells)
        if buys and self._sold:
            returning = self._sold & buys.keys()
            book.audit["structure_reentries"] += len(returning)
            self._sold.difference_update(returning)

    def finish(self, book):
        journal = super().finish(book)
        if (
            self._sold & book.holdings.keys()
            or len(self._sold) + book.audit["structure_reentries"] != book.audit["exit_fills"]
            or len(self.entries) != len(book.holdings) + book.audit["exit_fills"]
        ):
            raise ValueError("unreconciled structure exits and reentries")
        return journal


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown structure policy")
    return _Retracement(name)
