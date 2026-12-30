"""Ex-post attribution for complete, buy-only stock accounts. All amounts are CNY."""

from collections import Counter, defaultdict
from decimal import Decimal as D, localcontext

from app.backtest.cash_fees import money
from scripts.research.mixed_cash_account import INITIAL


def _distributions(stocks):
    # Without sales all old lots still exist. Recombine their rights before cent rounding.
    rights = Counter()
    for s, lots in stocks.tax.lots.items():
        for lot in lots:
            for right in lot.rights:
                rights[s, right.ex_date, right.cash_per_share] += lot.quantity
    cash, grants = defaultdict(D), Counter()
    deferred, declined = {}, set()
    for event in stocks._actions:
        s, day, kind = event["symbol"], event["day"], event["kind"]
        if kind in ("cash_dividend", "mixed", "bonus_share"):
            held, per = event["held"], event["cash_per_share"]
            if kind != "bonus_share":
                if per <= 0 or rights.pop((s, day, per), None) != held:
                    raise ValueError(f"unverified dividend entitlement for {s} on {day}")
            gross = money(held * per)
            added = int(held * event["extra_shares"])
            if event["deferred"]:
                deferred[s, day] = gross, added
                continue
        elif kind == "released":
            gross, added = event["gross"], event["added"]
            if deferred.pop((s, event["ex_date"]), None) != (gross, added):
                raise ValueError(f"unverified deferred settlement for {s} on {day}")
        elif kind == "unsupported" and not (event["cash_per_share"] or event["extra_shares"]):
            declined.add((s, day, event["held"]))
            continue
        elif kind == "declined_rights" and stocks.supplemental and not event["cash_effect"]:
            key = s, day, event["held"]
            if key not in declined or event["added"]:
                raise ValueError(f"unverified rights adjustment for {s} on {day}")
            declined.remove(key)
            continue
        elif kind == "estimated_shares" and stocks.supplemental and event["rounding"] == "floor":
            # A second record documents the fractional grant, including the original cash rate.
            continue
        else:
            raise ValueError(f"unsupported attribution event {kind} for {s} on {day}")
        cash[s] += gross
        grants[s] += added
    if rights or deferred or declined:
        raise ValueError("unmatched stock entitlements or settlement evidence")
    return cash, grants


def by_symbol(book, row):
    """Called after outcome and before encoding. A pending sale tax is not a cash debit."""
    if "blocked" in row or row["tax"] or row["fund_pnl"] or book.stocks.receivable:
        raise ValueError("expected a complete buy-only stock account")
    result = {}
    with localcontext(prec=64):
        for _, day, s, n, _, price, fee, change, *_ in book.fills:
            if type(n) is not int or n <= 0 or price <= 0 or fee < 0:
                raise ValueError("expected positive buy fills only")
            amount = money(price * n)
            if change != -amount - fee:
                raise ValueError(f"unreconciled cash debit for {s} on {day}")
            if s not in result:
                result[s] = dict(
                    first=len(result) + 1, day=day, fills=0, bought=0, amount=D(), friction=D()
                )
            item = result[s]
            item["fills"] += 1
            item["bought"] += n
            item["amount"] += amount
            item["friction"] += fee
        cash, grants = _distributions(book.stocks)
        if result.keys() != book.holdings.keys() or not cash.keys() <= result.keys():
            raise ValueError("unmatched filled stocks and closing inventory")
        for s, item in result.items():
            shares = book.holdings[s]
            if shares != item["bought"] + grants[s]:
                raise ValueError(f"unreconciled credited shares for {s}")
            price_pnl = shares * book.prices[s] - item["amount"]
            item.update(
                shares=shares,
                price_pnl=price_pnl,
                dividend=cash[s],
                net=price_pnl + cash[s] - item["friction"],
            )
        if (
            len(book.fills) != row["trades"]
            or sum(cash.values(), D()) != row["stock_gross"]
            or sum(x["friction"] for x in result.values()) != row["friction"]
            or sum(x["net"] for x in result.values()) != row["stock_pnl"]
            or row["stock_pnl"] != row["final"] - INITIAL
        ):
            raise ValueError("unreconciled stock attribution")
    return result


def split(left, right):
    """Compare two by_symbol results, before or after JSON encoding, on one paired start."""
    common = tuple(sorted(left.keys() & right.keys()))
    left_only = tuple(sorted(left.keys() - right.keys()))
    right_only = tuple(sorted(right.keys() - left.keys()))

    def total(side, symbols, field="net"):
        return sum((D(side[s][field]) for s in symbols), D())

    with localcontext(prec=64):
        shared = total(left, common) - total(right, common)
        a, b = total(left, left_only), total(right, right_only)
        price, dividend, fee = (
            total(left, left, key) - total(right, right, key)
            for key in ("price_pnl", "dividend", "friction")
        )
        tax = sum((D(t.get("tax", 0)) for t in left.values()), D()) - sum(
            (D(t.get("tax", 0)) for t in right.values()), D()
        )
        delta = shared + a - b
        if delta != price + dividend - fee - tax:
            raise ValueError("unreconciled stock contribution difference")
    return dict(
        common=common,
        left_only=left_only,
        right_only=right_only,
        common_delta=shared,
        left_net=a,
        right_net=b,
        delta=delta,
        price_delta=price,
        dividend_delta=dividend,
        friction_delta=fee,
        **(
            {"tax_delta": tax} if any("tax" in x for x in (*left.values(), *right.values())) else {}
        ),
    )
