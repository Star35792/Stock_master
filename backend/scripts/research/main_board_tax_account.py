"""Run the same main-board account with cash dividend tax posted before closing orders."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal as D
from functools import lru_cache

from app.backtest.cash_dividend_tax import CashDividendTaxLedger
from app.backtest.cash_fees import money, research_costs
from app.backtest.stock_scenario import UnsettledStockAction
from app.market.cash_trading import Auction, CashInstrument
from scripts.research import (
    compare_small_stock_etf as costs,
    main_board_account as regular,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    stock_suspension_ledger as suspension,
)


@lru_cache(maxsize=6000)
def instrument(symbol):
    # The actual dated checks are made by regular.Book at allocation, freeze, open and mark.
    return CashInstrument(symbol, "stock", paired.ranks.CATALOG)


@dataclass(frozen=True)
class Charges(costs.OpeningCosts):
    """Adapter for the legacy book. Impact is already part of its recorded cash debit."""

    post: bool = True

    def __post_init__(self):
        super().__post_init__()
        if self.scenario not in ("base", "stress") or type(self.post) is not bool:
            raise ValueError("unknown withholding comparison")
        object.__setattr__(self, "model", research_costs(stress=self.scenario == "stress"))
        if self.model.impact_bps != self.impact_bps:
            raise ValueError("inconsistent impact")

    @property
    def dividend_tax(self):
        # The old stress control alone withholds a flat rate at payment.
        return D() if self.post else super().dividend_tax

    def apply(self, *, reference_price, quantity, side, symbol, security_type, trade_date):
        if security_type != "stock":
            raise ValueError("ETF cannot enter the stock ledger")
        q = self.model.quote(instrument(symbol), trade_date, side, reference_price, quantity)
        if q.amount != reference_price*quantity:
            raise ValueError("notional drift")
        # Old account signatures include Decimal display scales, even on exact zero charges.
        return costs.Quote(
            q.fill_price, q.commission, q.stamp_duty if side == "sell" else D(),
            q.transfer_fee, q.exchange_fee, D().quantize(q.fill_price), q.impact,
        )


def verify_missing_dates(con, days, inputs):
    """Use the previous-close proxy only in the archive where actual dates are absent."""
    names = sorted(inputs.calendar)
    rows = con.execute("""
        SELECT symbol,ex_date,cash_dividend,record_date,payment_date,source_name,id
        FROM actions WHERE symbol IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ?
            AND cash_dividend>0 ORDER BY ALL
    """, [names, days[0], days[-1]]).fetchall()
    seen = {}
    for s, d, amount, record, paid, source, pk in rows:
        if record or paid or not (source or "").strip() or not pk or (s, d) in seen:
            raise ValueError("cash action requires an explicit settlement chronology")
        seen[s, d] = amount
    from_market = {
        (s, d): e.cash_per_share for d in days
        for s, e in inputs.events.get(d, {}).items() if e.cash_per_share
    }
    # On a suspension the regular input deliberately contains an unsupported placeholder.
    # Only a separately verified suspension record can supply the missing entitlement.
    gaps = seen.keys() - from_market.keys()
    if gaps:
        dated = suspension.sources(con, inputs, days)
        for key in sorted(gaps):
            s, d = key
            placeholder = inputs.events.get(d, {}).get(s)
            if (
                key not in inputs.suspended_days or placeholder is None
                or placeholder.kind != "unsupported"
            ):
                raise ValueError(f"missing or non-suspended cash event {key}")
            from_market[key] = suspension.terms(dated, key)[1].cash_per_share
    if seen != from_market:
        raise ValueError("cash terms differ from the market control")
    return dict(observations=len(rows), sha256=replay.digest(rows))


class Withholding:
    def __init__(self, universe, charges):
        super().__init__(universe, charges)
        self.tax = CashDividendTaxLedger(retain_days=False)
        self.sale_tax = {}
        self.paid_gross = self.old_withheld = D()
        self.notes = []
        self.share_days = 0

    def check_open(self, inputs, scenario, d, order):
        reason = super().check_open(inputs, scenario, d, order)
        if reason:
            return reason
        symbol = order.symbol
        key = symbol, d
        _, upper, lower = self.policy.bands[key]
        bar = inputs.quotes[key]
        check = Auction(
            instrument(symbol), d, bar.quality_status == "trusted" and not bar.is_suspect,
            not bar.is_suspended and key not in inputs.suspended_days, self.eligible(symbol, d),
            bar.open, upper, lower,
        )
        held = self.positions.get(symbol, 0)
        refusal = check.rejection(
            signal=order.decision, side="buy" if order.quantity > 0 else "sell",
            quantity=abs(order.quantity), held=held, sellable=held, limit=order.limit,
        )
        if refusal:
            raise UnsettledStockAction(f"cash auction mismatch {key} {refusal}")
        return None

    def opening(self, d, inputs, scenario):
        if scenario.tax_rate != self.costs.dividend_tax:
            raise ValueError("tax already withheld by another model")
        start, first = self.cash, len(self.trades)
        before = {s: q for s, q in self.positions.items() if q}
        super().opening(d, inputs, scenario)
        executed = self.trades[first:]
        today = dict(inputs.events.get(d, {}))
        if isinstance(scenario, suspension.Ledger):
            for symbol, item in scenario.pending.items():
                if item["ex_date"] == d:
                    today[symbol] = item["terms"]
        applied = (
            scenario.applied.get(d, {}) if isinstance(scenario, suspension.Ledger) else today
        )
        dividends = {
            s: event.cash_per_share for s, event in today.items()
            if event.cash_per_share and before.get(s)
        }
        buys, sells, credits = {}, {}, {}
        cash = start
        for t in executed:
            if t.symbol in buys or t.symbol in sells or t.symbol in applied:
                raise ValueError("multiple fills or same-symbol settlement during a fill")
            (buys if t.side == "buy" else sells)[t.symbol] = t.quantity
            amount = t.fill_price*t.quantity
            cash += (amount if t.side == "sell" else -amount) - t.commission
            if cash != t.cash_after:
                raise ValueError("unreconciled intraday cash")
        for s, event in applied.items():
            held = before.get(s, 0)
            if not held:
                continue
            if event.extra_shares:
                self.share_days += 1
                extra = self.positions[s]-held
                if extra < 0 or extra != int(held*event.extra_shares):
                    raise ValueError("unsupported grant credit")
                if extra:
                    credits[s] = extra
            gross = money(held*event.cash_per_share)
            withheld = money(gross*scenario.tax_rate)
            cash += gross-withheld
            self.paid_gross += gross
            self.old_withheld += withheld
        if cash != self.cash:
            raise ValueError("unreconciled daily distribution")
        if dividends or buys or sells or credits:
            r = self.tax.close(d, dividends=dividends, buys=buys, sells=sells, credits=credits)
        else:
            r = self.tax.close(d)
        if r.tax:
            if not sells or d in self.sale_tax:
                raise ValueError("duplicate tax debit or missing sale")
            if self.costs.post:
                self.sale_tax[d] = r.tax
                self.cash -= r.tax
        if r.movements:
            self.notes.append((
                d, r.gross, r.tax, [(m.symbol, m.opening, m.buys, m.sells, m.credits,
                                      m.right.cash_per_share if m.right else None)
                                     for m in r.movements],
                [(x.symbol, x.lot.acquired, x.lot.quantity, x.basis, x.rate, x.tax)
                 for x in r.lines if x.basis],
            ))
        if (
            self.tax.positions != {s: q for s, q in self.positions.items() if q}
            or self.cash != cash-(r.tax if self.costs.post else D()) or self.cash < 0
        ):
            raise ValueError("tax ledger not reconciled before close")

    def reconciliation(self):
        total = self.tax.summary()
        if (
            total["days"] != len(self.daily) or total["gross"] != self.paid_gross
            or total["dividends"] != total["proxy_dividends"]
            or sum(self.sale_tax.values(), D()) != (total["tax"] if self.costs.post else D())
            or self.costs.post and self.old_withheld
            or sum((row[2] for row in self.notes), D()) != total["tax"]
        ):
            raise ValueError("unreconciled sale tax or distributions")
        gross_basis = Counter()
        lines = []
        for d, _, _, _, entries in self.notes:
            for entry in entries:
                gross_basis[entry[-2]] += entry[-3]
                lines.append((d, *entry))
        if (
            sum(gross_basis.values(), D()) != total["sold_basis"]
            or sum((r[-1] for r in lines), D()) != total["tax"]
        ):
            raise ValueError("FIFO slices do not sum")
        return dict(
            **total, grant_events=self.share_days, withheld_on_payment=self.old_withheld,
            posted_days=len(self.sale_tax), sales_with_rights=len(lines),
            journal_sha256=replay.digest(self.notes),
        )


class TaxBook(Withholding, regular.Book):
    pass


class DeferredTaxBook(Withholding, paired.Deferred):
    pass


def create(mode, universe, *, post=True):
    if mode not in ("base", "stress", "defer_floor", "defer_stress"):
        raise ValueError("unsupported cash scenario")
    state = paired.Account(mode, universe)
    factory = DeferredTaxBook if isinstance(state.book, paired.Deferred) else TaxBook
    state.book = factory(universe, Charges(state.book.costs.scenario, post))
    return state
