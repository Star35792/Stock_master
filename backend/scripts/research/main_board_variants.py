"""Common full-account controls for the two preregistered main-board comparisons."""

from collections import Counter, defaultdict
from decimal import Decimal as D

from scripts.research import (
    attribute_main_board_returns as attribution,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)

PLAN = "801609b"
CONTROL = "trend"
MODES = attribution.MODES


class Concentration:
    """Observe after settlement and marking, without exposing a statistic to the strategy."""

    def __init__(self, universe, charges):
        super().__init__(universe, charges)
        self.active = self.unknown = self.above = 0
        self.share_sum = self.maximum = self.equity_share_sum = D()

    def mark(self, d, inputs):
        super().mark(d, inputs)
        point = self.daily[-1]
        if not point.market_value:
            return
        totals = defaultdict(D)
        for s, q in self.positions.items():
            if q:
                label = (inputs.industries[d].get(s) or "").strip() or "unknown"
                totals[label] += self.prices[s]*q
        if sum(totals.values(), D()) != point.market_value:
            raise ValueError("inconsistent industry attribution")
        largest = max(totals.values())
        self.active += 1
        self.unknown += "unknown" in totals
        self.share_sum += largest/point.market_value
        weight = largest/point.total_equity
        self.equity_share_sum += weight
        self.maximum = max(self.maximum, weight)
        self.above += weight > self.settings["max_industry_weight"]

    def sectors(self, row):
        if self.active != len(self.daily)-row["flat_days"]:
            raise ValueError("inconsistent occupied days")
        return dict(
            active=self.active, unknown=self.unknown, above=self.above, maximum=self.maximum,
            invested=self.share_sum/self.active if self.active else None,
            whole=self.equity_share_sum/len(self.daily),
        )


class Book(Concentration, paired.account.Book):
    pass


class Deferred(Concentration, paired.Deferred):
    pass


def accounts(catalog, arms, regular=Book, delayed=Deferred):
    if arms[0] != CONTROL or len(set(arms)) != 4 or len(arms) != 4:
        raise ValueError("expected four distinct arms")
    states = {}
    for i in range(60):
        for name in arms:
            for mode in MODES:
                state = paired.Account(mode, catalog)
                cls = delayed if isinstance(state.book, paired.Deferred) else regular
                state.book = cls(catalog, state.book.costs)
                states[60, i, name, mode] = state
    return states


def compact(row):
    # Retain one digest of the complete record, not a second copy of its monthly path.
    keys = (
        "blocked", "days", "orders", "trades", "audit", "reasons", "pending", "deferred",
        "retries", "orders_sha256", "trades_sha256", "equity_sha256", "drawdown",
        "peak_loss", "total", "final", "exposure", "flat_days", "costs", "turnover",
        "decisions", "mean_budget", "zero_budget", "peak_names", "terminal_value",
    )
    return dict(
        **{k: row[k] for k in keys if k in row}, row_sha256=replay.digest(row),
        adjustments=len(row["adjustments"]), released=len(row.get("released", [])),
    )


def results(label, days, states, past, anchor, context):
    controls = {k: v for k, v in states.items() if k[2] == CONTROL}
    prior = attribution.observed(label, days, controls, past, anchor)
    if len(states) != 960 or len(prior) != 240:
        raise ValueError("missing variant or original control")
    ends = carry.month_ends(days)
    records, processed, histories = [], Counter(), {}
    for key, state in states.items():
        clock, i, name, mode = key
        origin = prior[clock, i, CONTROL, mode]
        result = origin if name == CONTROL else state.outcome(days, days[i::clock], ends)
        details = {}
        if "total" in result:
            book = state.book
            details["activity"] = attribution.activity(book, days, i, result)
            details["sectors"] = book.sectors(result)
            if (
                result["days"] != len(days) or result["audit"].get("buy_normal", 0)
                != result["costs"]["buy"]
            ):
                raise ValueError("inconsistent permission or trading calendar")
        if "blocked" in result or "total" in result:
            processed[name, mode] += 1
        histories[key] = replay.digest(result)
        base = compact(result)
        if result == origin:
            base = dict(original=True, row_sha256=base["row_sha256"])
        records.append(dict(
            name=name, offset=i, mode=mode, row=base, **details, **context.details(state),
        ))
    if len(processed) != 16 or set(processed.values()) != {60}:
        raise ValueError("incomplete account grid")
    return dict(
        sessions=len(days), calendar_sha256=replay.digest(days), checked=len(prior),
        accounts=records, rows_sha256=replay.digest(sorted(histories.items())),
    )


def run(context):
    anchor, past, _, windows = attribution.replay_windows(context.accounts, context.advance)
    return dict(
        research_only=True, ex_post=True, pit_verified=False,
        tradability_verified=False, survivorship_bias_resolved=False,
        version=context.version, plan=PLAN, anchor_sha256=attribution.SHA256,
        ranks_sha256=anchor["ranks_sha256"], market_sha256=anchor["market_sha256"],
        release=anchor["release"], status_sha256=anchor["status_sha256"],
        catalog_sha256=anchor["catalog_sha256"], suspensions=anchor["suspensions"],
        design=context.design(),
        periods={
            label: results(label, days, states, past, anchor, context)
            for label, (days, states) in windows.items()
        },
    )
