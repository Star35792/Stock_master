"""Registered, close-only liquidation decisions. Every new book uses L's exact entry queue."""

from dataclasses import dataclass
from decimal import Decimal as D
from itertools import product

from app.backtest.cash_fees import money
from scripts.research import liquidity_exit_inputs as source

sim, run, book = source.sim, source.run, source.book
ANCHORS = ("B", "L", "ML", "XL")
CAPS = {f"C{k}": k for k in (1, 3, 5, 10, 15)}
ARMS = ("W", "J", *CAPS, "U")
PAIRS = tuple((name, "L") for name in ARMS) + (
    ("XL", "L"), ("L", "ML"), ("L", "B"),
)
LABELS = {
    "W": "五日起量退未盈利", "J": "活跃时暂缓趋势退出",
    "U": "只按月限与期末", **{n: f"趋势加{k}日上限" for n, k in CAPS.items()},
}
REASONS = {
    "trend": "趋势失效", "invalid": "活跃失效", "month": "月限预留", "end": "期末",
    "fade": "量退未盈利", "cap": "日数上限",
}


def trigger(name, age, standard, reading, gross):
    """The existing pending sale is immutable. The caller checks only uncommitted lots."""
    if name not in ARMS or age < 1:
        raise ValueError("invalid registered liquidation rule")
    if standard in ("month", "end"):
        return standard
    if standard not in ("", "trend"):
        raise ValueError("unknown original exit")
    if name == "U":
        return ""
    if standard:
        if name == "J" and reading and reading.passes("L") is True:
            return ""
        return standard
    if name in CAPS and age >= CAPS[name]:
        return "cap"
    if name == "W" and age >= 5 and reading and reading.ratio <= 1 and gross <= 0:
        return "fade"
    return ""


@dataclass(slots=True)
class ExitLot(book.Lot):
    policy: str = ""
    notional: D = D()
    dividends: D = D()
    observation: object = None
    marked: D = D()
    postponed: bool = False

    def check(self, i, count, trend, valid):
        if self.intent:
            return
        if valid is not None:
            raise ValueError("old signal-loss variant not an exit input")
        book.Lot.check(self, i, count, trend, None)
        standard = self.intent
        if self.postponed and trend is None and not standard:
            # Missing momentum cannot prove recovery from a previously confirmed exit.
            self.intent = "trend"
        else:
            self.intent = trigger(
                self.policy, i-self.start+1, standard, self.observation, self.marked,
            )
        self.postponed = self.policy == "J" and standard == "trend" and not self.intent


class Account(book.Account):
    """Preserve all original cash, budget, action, holding and retry behavior."""

    def __init__(self, setup, market, calendar, *, trace=False):
        super().__init__(setup, market, calendar, trace=trace)
        if setup.name not in ARMS or setup.interval != book.INTERVAL:
            raise ValueError("exit study cannot change the entry schedule")
        self.action_cursor = 0

    def _after_open(self, market, blocked, retry, buys, sells, first):
        super()._after_open(market, blocked, retry, buys, sells, first)
        for _, _, s, n, _, price, *_ in self.fills[first:]:
            if n > 0:
                lot = self.lots[s]
                self.lots[s] = ExitLot(
                    lot.bought, lot.start, lot.deadline, lot.due,
                    policy=self.setup.name, notional=n*price,
                )

    def decision(self, market, candidates, equity):
        # A cash distribution belongs to the lot that held the shares before ex-date.
        actions = self.stocks._actions
        for a in actions[self.action_cursor:]:
            if a.get("cash_per_share"):
                self.lots[a["symbol"]].dividends += money(a["held"]*a["cash_per_share"])
        self.action_cursor = len(actions)
        watched = []
        for s, lot in self.lots.items():
            if not lot.intent:
                lot.observation = candidates.evidence.get(s)
                lot.marked = self.holdings[s]*self.prices[s]+lot.dividends-lot.notional
                watched.append(lot)
                if self.setup.name == "W" and len(self.days)-lot.start >= 5:
                    self.audit["missing_amount"] += lot.observation is None
        plan = super().decision(market, candidates, equity)
        if self.setup.name == "J":
            self.audit["deferred_trend_days"] += sum(lot.postponed for lot in watched)
        return plan


class NoImpact(Account):
    tariffs = book.NoImpact.tariffs


def frames(close):
    liquid = close.candidates("L")
    selected = {name: close.candidates(name) for name in ANCHORS}
    if selected["XL"] != liquid or len(liquid) != len(selected["ML"]):
        raise ValueError("inconsistent original entry schedules")
    selected.update(dict.fromkeys(ARMS, liquid))
    return {
        name: sim.ex.Frame(name=name, day=close.day, queue=queue,
                           evidence=close.evidence, trend=close.trend)
        for name, queue in selected.items()
    }


def build(name, offset, sup, fee, funds, days, trace):
    cfg = book.ledger.Setup(name, book.INTERVAL, offset, sup, fee == "stress")
    if name in ANCHORS:
        cls = book.NoImpact if fee == "F" else book.Account
    else:
        cls = NoImpact if fee == "F" else Account
    return cls(cfg, funds, days, trace=trace)


def books(funds, days):
    for n, i, sup, f in product(ANCHORS+ARMS, run.OFFSETS, (False, True), book.FEES):
        trace = n in ARMS and not sup and not i and f != "stress" and len(days) > run.BLOCK
        yield f, build(n, i, sup, f, funds, days, trace), []
