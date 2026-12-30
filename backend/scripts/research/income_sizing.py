"""One-lot portfolio sizing on a causal, synchronized history of the H positions."""

from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from app.market.cash_trading import LOT
from app.strategies.income_variance import WINDOW, Series
from scripts.research import (
    income_impact as impact,
    income_resizing as resize,
    replay_pure_stock as pure,
)

ARMS = resize.ARMS
policy = resize.policy
INPUT = "825f305eeb6e1f936f3d65f1698e19a715230921408fa1791fa676df3778c27c"
TAPE = "59e6859f4613783c2147f134a1aa4b85c86c3ab46ccf7008b113967907906d36"


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    impact: impact.ImpactDay
    series: Mapping[str, Series]


def _project(prices):
    """A gap always consumes a session. No splicing around missing observations."""
    window = deque(maxlen=WINDOW + 1)
    for day, tape in prices.items():
        if (
            tape.day != day
            or (window and window[-1].day >= day)
            or (window and not window[-1].rows.keys() <= tape.rows.keys())
        ):
            raise ValueError("misaligned or shortened sizing history")
        window.append(tape)
        complete = {}
        if len(window) == WINDOW + 1:
            for symbol in window[0].rows:
                series = Series.observe(tuple(t.rows[symbol].quote for t in window))
                if series is not None:
                    complete[symbol] = series
        yield day, MappingProxyType(complete)


def _summary(menus):
    daily = []
    count = 0
    for day, menu in menus.items():
        if menu.day != day or menu.impact.day != day:
            raise ValueError("different sizing session")
        count += len(menu.series)
        daily.append(
            (day, impact.digest(sorted((s, v.close_fen, v.rates) for s, v in menu.series.items())))
        )
    return dict(
        sessions=len(menus),
        complete=count,
        returns_sha256=impact.digest(daily),
    )


def verify(menus, proof):
    validate_proof(proof)
    impact.verify({d: m.impact for d, m in menus.items()}, proof["prices"], menus)
    if _summary(menus) != proof["sizing"]:
        raise ValueError("changed one-lot sizing observations")


def validate_proof(proof):
    if set(proof) != {"prices", "sizing"}:
        raise ValueError("unexpected sizing inputs")
    prices, sizing = proof["prices"], proof["sizing"]
    impact.validate_proof(prices)
    if (
        prices["input_sha256"] != INPUT
        or prices["signal_sha256"] != TAPE
        or type(sizing["complete"]) is not int
        or prices["sessions"] != sizing["sessions"]
        or not 0 <= sizing["complete"] <= prices["observations"]
        or len(sizing["returns_sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in sizing["returns_sha256"])
    ):
        raise ValueError("invalid sizing input coverage")


def combine(menus, moves):
    prices, proof = moves
    if not menus or list(menus) != list(prices):
        raise ValueError("different sizing calendars")
    impact.verify(prices, proof, menus)
    joint = {}
    for d, rows in _project(prices):
        m = menus[d]
        joint[d] = Menu(m.day, m.old, m.close, m.previous, prices[d], rows)
    return MappingProxyType(joint), dict(prices=proof, sizing=_summary(joint))


def prepare(history, menus):
    return combine(menus, impact.prepare(history, menus))


def validate_trades(row, stocks):
    """Reconcile every remaining share and FIFO charge on the restored account."""
    book = row["journal"]
    initial = {s: n for _, _, s, n, _ in book["entries"]}
    changes = book["resizes"]
    if (
        len(initial) != len(book["entries"])
        or initial.keys() != stocks.keys()
        or book["exits"]
        or len({v["signal"] for v in changes}) != len(changes)
    ):
        raise ValueError("invalid original holdings or duplicate adjustments")
    quantities, taxes = Counter(), Counter()
    counts = Counter()
    for event in changes:
        s, f, side = event["symbol"], event["status"], event["side"]
        if (
            s not in initial
            or side not in ("add", "cut")
            or (side == "cut" and row["name"] == resize.ADD)
            or (side == "add" and row["name"] == resize.CUT)
            or f not in ("filled", "rejected", "pending")
            or event["quantity"] != (LOT if side == "add" else -LOT)
            or event["held"] + event["quantity"] < LOT
        ):
            raise ValueError("unexpected sizing trade")
        counts[side, f] += 1
        if f == "filled":
            if not 0 <= Decimal(event["tax"]) <= Decimal(event["tax_cap"]):
                raise ValueError("unfunded partial-sale tax")
            quantities[s, side] += LOT
            taxes[s] += Decimal(event["tax"])
    for s, item in stocks.items():
        if (
            item["shares"] <= 0
            or item["bought"] != initial[s] + quantities[s, "add"]
            or item["sold"] != quantities[s, "cut"]
            or Decimal(item["tax"]) != taxes[s]
        ):
            raise ValueError("unmatched adjusted stock or tax")
    for side in ("add", "cut"):
        a = row["audit"]
        prefix = f"resize_{side}_"
        if (
            a.get(prefix + "signals", 0) != a.get(prefix + "orders", 0)
            or a.get(prefix + "orders", 0)
            != sum(counts[side, t] for t in ("filled", "rejected", "pending"))
            or counts[side, "filled"] != a.get(prefix + "fills", 0)
            or counts[side, "rejected"] != a.get(prefix + "rejects", 0)
            or counts[side, "pending"] != a.get(prefix + "pending", 0)
        ):
            raise ValueError("unreconciled one-lot orders")
