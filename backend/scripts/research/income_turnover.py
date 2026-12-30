"""Ex-post CNY attribution for pure stock accounts with sales or re-entry."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal as D, localcontext

from app.backtest.cash_dividend_tax import TaxDay
from app.backtest.cash_fees import money
from scripts.research import mixed_stock_actions as stocks
from scripts.research.mixed_cash_account import INITIAL
from scripts.research.replay_dynamic_stock_pool import digest


@dataclass(slots=True)
class _Flow:
    bought: int = 0
    sold: int = 0
    grants: int = 0
    dividend: D = D()
    tax: D = D()
    partial: bool = False


class Ledger(stocks.Ledger):
    """Observe the settled FIFO journal without retaining tax days or changing settlement."""

    def __init__(self, *, supplemental=False):
        super().__init__(supplemental=supplemental)
        self.flows = defaultdict(_Flow)

    def _note(self, item: TaxDay):
        super()._note(item)
        for movement in item.movements:
            flow = self.flows[movement.symbol]
            flow.bought += movement.buys
            flow.sold += movement.sells
            flow.grants += movement.credits
            flow.dividend += movement.gross
            if (movement.buys and movement.opening) or (movement.sells and movement.closing):
                flow.partial = True
        for line in item.lines:
            # FIFO already allocates rounding by lot within each symbol and sale date.
            self.flows[line.symbol].tax += line.tax


def by_symbol(book, row, *, allow_partial=False) -> dict[str, dict]:
    """After successful outcome, before encoding. Deduct debits only, never pending tax."""
    ledger = book.stocks
    if (
        "blocked" in row
        or not isinstance(ledger, Ledger)
        or row["fund_pnl"]
        or row["fund_exposure"]
        or ledger.receivable
    ):
        raise ValueError("expected a complete instrumented pure stock account")
    if (
        digest(book.fills) != row["fills_sha256"]
        or digest(ledger.summary()) != row["stock_actions"]
        or ledger.tax.positions != book.holdings
    ):
        raise ValueError("unmatched stock journal or inventory")

    result = {}
    with localcontext(prec=64):
        for _, day, symbol, n, _, price, fee, change, *_ in book.fills:
            if type(n) is not int or not n or price <= 0 or fee < 0:
                raise ValueError("invalid signed stock fill")
            amount = money(price * n)
            if change != -amount - fee:
                raise ValueError(f"unreconciled fill for {symbol} on {day}")
            if symbol not in result:
                result[symbol] = dict(
                    fills=0,
                    bought=0,
                    sold=0,
                    price_pnl=D(),
                    friction=D(),
                )
            item = result[symbol]
            item["fills"] += 1
            item["bought" if n > 0 else "sold"] += abs(n)
            item["price_pnl"] -= amount
            item["friction"] += fee

        if result.keys() != ledger.flows.keys() or not book.holdings.keys() <= result.keys():
            raise ValueError("unmatched fills and stock movements")
        for symbol, item in result.items():
            flow = ledger.flows[symbol]
            shares = book.holdings.get(symbol, 0)
            if (
                (flow.partial and not allow_partial)
                or (flow.bought, flow.sold) != (item["bought"], item["sold"])
                or shares != flow.bought + flow.grants - flow.sold
            ):
                scope = "reconciled trades" if allow_partial else "full entries and exits"
                raise ValueError(f"expected {scope} for {symbol}")
            if shares:
                item["price_pnl"] += shares * book.prices[symbol]
            item.update(
                shares=shares,
                grants=flow.grants,
                dividend=flow.dividend,
                tax=flow.tax,
                net=item["price_pnl"] + flow.dividend - item["friction"] - flow.tax,
            )

        if len(book.fills) != row["trades"] or row["stock_pnl"] != row["final"] - INITIAL:
            raise ValueError("unreconciled stock trades or final equity")
        for field, total in (
            ("dividend", "stock_gross"),
            ("tax", "tax"),
            ("friction", "friction"),
            ("net", "stock_pnl"),
        ):
            if sum((item[field] for item in result.values()), D()) != row[total]:
                raise ValueError(f"unreconciled stock attribution for {total}")
    return result
