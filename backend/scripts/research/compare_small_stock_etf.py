"""Match the stock and ETF observation dates and explicit opening cash impact."""

import json
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal as D
from functools import partial
from pathlib import Path
from statistics import mean

from app.backtest.fees import FeeResult
from scripts.research import (
    challenge_small_stock_downside as low,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_etf_account as fund,
    small_etf_controls as c,
    small_etf_market as m,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

SOURCES = {
    "decisions": ("20261228-0605-small-matched-plans.json", carry.DECISIONS),
    "study": ("20261228-0541-small-drawdown-phases.json", carry.SCHEDULE),
    "half": ("20261228-0625-small-continuous-bound.json", low.market.ARCHIVE),
    "picks": ("20261228-0709-small-downside-exact.json", low.ARCHIVE),
    "low": (
        "20261228-0715-small-downside.json",
        "4f4e4fe8cddfda93e791a2e7e7c0812bb94d1f17b8ea3b215d7cdc3882a93789",
    ),
    "fund": (c.ARCHIVE, c.CHECKSUM),
}
CONTROL, CANDIDATE = "half", "low"
BOOKS = (CONTROL, CANDIDATE, "half_open", "low_open")
FUND_CASES = ("equity50", "equal", "inverse")


@dataclass(frozen=True)
class Quote(FeeResult):
    impact: D

    @property
    def total_fee(self):
        return super().total_fee + self.impact


class OpeningCosts(small.Costs):
    """Keep the quoted open, charge commission and stock taxes on actual notional."""

    version = "small_stock_open_charge_v1"

    @property
    def bps(self):
        return D()  # Do not move the fill or charge the prior price slippage twice.

    @property
    def impact_bps(self):
        return 50 if self.scenario == "stress" else 15

    def apply(self, **kwargs):
        base = super().apply(**kwargs)
        if base.fill_price % small.CENT or base.slippage_cost:
            raise ValueError("unexpected tick or implicit stock slippage")
        volume = base.fill_price*kwargs["quantity"]
        impact = (volume*self.impact_bps/10000).quantize(small.CENT, rounding=ROUND_HALF_UP)
        return Quote(**vars(base), impact=impact)


def expenses(trades, costs):
    result = small.cost_summary(trades, costs)
    if isinstance(costs, OpeningCosts):
        # BacktestTrade.commission is the entire cash debit, including our explicit impact.
        impact = sum((
            fund.money(x.quantity*x.fill_price*costs.impact_bps/10000) for x in trades
        ), D())
        result["impact"] = impact
        result["fees"] -= impact
    else:
        result["impact"] = D()
    if (
        sum(result[k] for k in ("stamp_duty", "commission", "transfer_fee", "exchange_fee"))
        != result["fees"]
        or result["friction"] != result["fees"]+result["impact"]+result["slippage_cost"]
    ):
        raise ValueError("opening expenses do not add up")
    return result


def observed(book, days, origins, bands):
    points = [x for x in book.daily if x.trade_date <= m.END]
    trades = [x for x in book.trades if x.trade_date <= m.END]
    orders = [x for x in book.orders if x.decision < m.END]
    view = locked.Book(
        book.costs, None, daily=points, trades=trades, orders=orders,
        budgets=[x for x in book.budgets if x[0] <= m.END],
    )
    view.validate_orders(days)
    if sum(origins.values()) != len(trades):
        raise ValueError("missing prefix band source")
    if not trades and any(weight for _, weight, _, _ in view.budgets):
        # A later trade cannot turn an all-rejected prefix into invested history.
        # An intentional zero-budget path still earns the declared cash return.
        return dict(blocked="no fills", days_before_stop=len(days), trades_before_stop=0)
    levels = [p.total_equity for p in points]
    fees = expenses(trades, book.costs)
    return dict(
        final=levels[-1], total=levels[-1]/small.CASH-1, **small.drawdown_path(points, small.CASH),
        exposure=mean(p.market_value/p.total_equity for p in points),
        flat_days=sum(not p.market_value for p in points),
        trades=len(trades), orders=len(orders), origins=origins, quote_checks=bands,
        turnover=fees["notional"]/mean(levels), costs=fees,
        equity_sha256=replay.digest(levels), trade_sha256=replay.digest(trades),
        month_ends=[levels[i] for i in carry.month_ends(days)],
    )


class Matched(carry.Account):
    def __init__(self, mode, *, name, output):
        super().__init__(mode)
        self.name = name
        self.output = output
        self.prefix = Counter()
        self.quotes = Counter()
        costs = self.book.costs
        if name.endswith("_open"):
            costs = OpeningCosts(costs.scenario)
        kind = low.Observed if name.startswith(CANDIDATE) else locked.Book
        self.book = kind(costs, None)

    def apply(self, con, market, days, weights, guard, prefix=None):
        before = len(self.book.trades)
        super().apply(con, market, days, weights, guard, prefix)
        # High/low and daily amount enter the audit only after orders have executed.
        inputs, inferred = market
        selected = inputs.audit if self.mode == "stored" else inferred
        for x in self.book.trades[before:]:
            if x.trade_date > m.END:
                continue
            key = x.symbol, x.trade_date
            bar = inputs.quotes[key]
            self.prefix["adjacent" if key in selected.adjacent_keys else "stored_or_own"] += 1
            self.quotes["off_tick"] += bool(x.fill_price % small.CENT)
            self.quotes["out_of_range"] += not bar.low <= x.fill_price <= bar.high
            if x.reference_price != bar.open or not bar.low <= bar.open <= bar.high:
                raise ValueError("inconsistent observed opening price")
            if self.name.endswith("_open") and x.fill_price != bar.open:
                raise ValueError("opening cash model moved price")

    def summary(self, days, grid, ends):
        row = super().summary(days, grid, ends)
        b = self.book
        if "total" in row and self.name.startswith(CANDIDATE):
            row.update(
                held_sha256=replay.digest(b.owned), targets_sha256=replay.digest(b.targets),
                same_trades_before_friction=row["total"]+row["costs"]["friction"]/small.CASH,
            )
        matched = [d for d in days if d <= m.END]
        key = grid[0], self.mode, self.name
        if key in self.output:
            raise ValueError("duplicate comparison row")
        if "blocked" in row and row["blocked"] != "no fills":
            if len(b.daily) >= len(matched):
                raise ValueError("a later blocker must not exclude an earlier complete account")
            self.output[key] = dict(
                blocked=row["blocked"], days_before_stop=len(b.daily),
                trades_before_stop=len(b.trades),
            )
        else:
            self.output[key] = observed(b, matched, self.prefix, self.quotes)
        return row


def references(root):
    blobs = {k: (root/name).read_bytes() for k, (name, _) in SOURCES.items()}
    reports = {k: low.risk.read_archive(v, SOURCES[k][1]) for k, v in blobs.items()}
    baskets = low.restore(reports["picks"], reports["decisions"], reports["half"])
    days = list(baskets["A"])
    common = [d for d in days if d <= m.END]
    etf = reports["fund"]["scenarios"]["matched"]
    if (
        len(common) != 2185 or (common[0], common[-1]) != (m.MATCHED, m.END)
        or replay.digest(common) != etf["calendar_sha256"]
        or [common[i].isoformat() for i in carry.month_ends(common)] != etf["months"]
        or (m.CASH, fund.RATE, fund.MINIMUM, m.LOT, m.INTERVAL)
        != (small.CASH, small.RATE, small.MINIMUM, small.LOT, carry.HOLD)
        or (fund.MODES["base"], fund.MODES["stress"]) != ((15, 0), (50, 0))
        or reports["fund"]["modes"] != {k: list(v) for k, v in fund.MODES.items()}
    ):
        raise ValueError("incompatible common calendar or execution settings")
    return blobs, reports, baskets["A"], days, common


def run(root=Path("data/backtests")):
    blobs, prior, targets, days, common = references(root)
    output = {}
    budgets = dict.fromkeys(days, low.turn.HALF)
    source = carry.run(
        blobs["decisions"], blobs["study"], names=(carry.BASE, *BOOKS),
        extra=dict.fromkeys(BOOKS, budgets),
        variants={n: partial(Matched, name=n, output=output) for n in BOOKS},
        baskets={n: targets for n in BOOKS if n.startswith(CANDIDATE)},
    )
    low.market.verify_control(source, prior["half"])
    funds = prior["fund"]["scenarios"]["matched"]
    rows = []
    for i, p in enumerate(source["phases"]):
        first = common[i]
        fp = funds["phases"][i]
        if p["first"] != first or fp["offset"] != i or fp["first"] != first.isoformat():
            raise ValueError("different ETF review dates")
        accounts = {}
        for mode, full in p["accounts"].items():
            if (
                full[CONTROL] != full[carry.BASE]
                or json.loads(json.dumps(full[CANDIDATE], default=str))
                != prior["low"]["phases"][i]["accounts"][mode]["A"]
            ):
                raise ValueError("stock reference has changed")
            account = {n: output.pop((first, mode, n)) for n in BOOKS}
            if mode in ("base", "stress"):
                for n, v in account.items():
                    if "total" in v and n.endswith("_open"):
                        v["versus"] = {}
                        for arm in FUND_CASES:
                            other = fp["scenarios"][mode]["accounts"][arm]
                            v["versus"][arm] = dict(
                                stock_net_minus_fund=v["total"]-D(other["total"]),
                                stock_dd_improvement=v["drawdown"]-D(other["drawdown"]),
                            )
            accounts[mode] = account
        rows.append(dict(offset=i, first=first, accounts=accounts))
    if output or len(rows) != carry.HOLD:
        raise ValueError("incomplete stock/ETF comparisons")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, sources=SOURCES, start=common[0], end=common[-1],
        stock_fee=OpeningCosts.version, impact={"base": 15, "stress": 50},
        initial_cash=small.CASH, commission_rate=small.RATE, minimum_commission=small.MINIMUM,
        months=funds["months"], sessions=len(common), phases=rows,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
