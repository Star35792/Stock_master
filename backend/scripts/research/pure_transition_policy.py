"""Transfer one annual deterioration event to the entire daily B universe."""

from scripts.research import (
    disclosed_stock_policy as annual,
    pure_stock_signals as signals,
)

VERSION = "pure_stock_transition_v1"
PLAN = "20261228-2107-pure-stock-transition"
PRIMARY, NEGATIVE, BOTH = (
    "exit_b_transition", "exit_b_negative", "exit_b_transition_negative",
)
NAMES = (PRIMARY, NEGATIVE, BOTH)
CONTROLS = tuple(
    (name, control) for name in NAMES for control in ("exit_daily", "exit_hold")
) + ((BOTH, NEGATIVE), (BOTH, PRIMARY))
_CAUSES = ("nonpositive_parent", "nonpositive_adjusted", "negative_operating_cash")
orders = signals.orders


def contract():
    return {
        name: dict(
            queue="income", daily=True, entry="negative" if name != PRIMARY else "full_b",
            sell="hold" if name == NEGATIVE else "deterioration",
            all_industries=True, ordinary_sha256=annual._INDUSTRIES,
            known_negative=list(_CAUSES), missing="retain_daily_b",
            exit_requires=(
                [] if name == NEGATIVE else [
                    "held_previous_close", "both_ordinary", "healthy_previous",
                    "first_close_after_notice", "consecutive_years", "previous_not_withdrawn",
                    "matching_prior_parent_cash", "negative_now", "no_same_day_departure",
                    "once_per_company_fiscal_year",
                ]
            ),
            research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
        ) for name in NAMES
    }


def causes(item):
    """Incomplete data is neither favourable nor adverse news."""
    if item is None or not item.level:
        return None
    return [key for key, value in zip(_CAUSES, (
        item.parent_holder_net_profit <= 0, item.adjusted_parent_profit <= 0,
        item.act_cash_flow_net < 0,
    ), strict=True) if value]


def transition(menu, s, prior, current):
    p = menu.previous_day
    if p is None or current is None or current.day < p:
        return "no_new_disclosure"
    if not p <= current.day < menu.day or current.symbol != s:
        raise ValueError("invalid transition clock")
    if prior is None:
        return "no_reference"
    if prior.day >= p or prior.symbol != s:
        raise ValueError("invalid previous reference")
    if current.year != prior.year+1:
        return "not_adjacent"
    if s in menu.invalidated:
        return "withdrawn"
    reasons, old = causes(current), causes(prior)
    if reasons is None or old is None:
        return "incomplete"
    if old:
        return "already_negative"
    if not reasons:
        return "still_healthy"
    known = current.prior.get(prior.year, {})
    for field in (annual.PARENT, annual.CASH):
        if known.get(field) is None:
            return "missing_comparable"
        if known[field] != getattr(prior, field):
            return "different_comparable"
    if s in menu.previous_income and not any(q.symbol == s for q in menu.close["income"]):
        return "same_day_departure"
    return "transition"


def _reference(item):
    if item is None:
        return None
    return dict(year=item.year, day=item.day, batch_id=item.batch_id, sha256=item.sha256)


def _visible(menu, s):
    item = annual._visible(menu.reports, s, menu.day)
    if s in menu.reports and item is None:
        raise ValueError("report not public or no longer current at this close")
    return item


class Policy(annual.Policy):
    """Reuse the original daily book and its signed order and purchase journals."""

    def __init__(self, name):
        rule = contract()[name]
        signals.Signals.__init__(self, "exit_daily")
        self.name, self.stage, self.sell = name, rule["entry"], rule["sell"]
        self.buy_signals, self._buys, self._held_reports = [], {}, {}
        self._labels, self.changes, self._used = {}, [], set()

    def _select(self, book, market, menu, equity):
        queue = menu.close["income"]
        if len(queue) > orders.rank.KEEP or len({p.symbol for p in queue}) != len(queue):
            raise ValueError("changed B shortlist")
        allowed, selected = [], {}
        for rank, pick in enumerate(queue, 1):
            s = pick.symbol
            if s in book.holdings:
                continue
            if pick.source != "income" or market.industry(s) != pick.industry:
                raise ValueError("unmatched B candidate or industry")
            item = None
            if pick.industry in annual.ORDINARY:
                item = _visible(menu, s)
            if self.stage == "negative" and causes(item):
                book.audit["entry_negative"] += 1
                continue
            allowed.append(pick)
            selected[s] = rank, pick.industry, item
        new = signals._entries(book, market, equity, allowed)
        for s, target in new.items():
            rank, label, item = selected[s]
            event = dict(
                symbol=s, signal=market.day, industry=label, queue="income", rank=rank,
                entry=self.stage, target=target.shares, status="planned", report=_reference(item),
            )
            self._buys[s] = event, item
            self.buy_signals.append(event)
            book.audit["buy_signals"] += 1
        return new

    def opened(self, book, market, buys, sells, first):
        if self.sell != "hold":
            for s in buys:
                self._labels[s] = self._buys[s][0]["industry"]
            for s in sells:
                self._labels.pop(s)
        super().opened(book, market, buys, sells, first)
        # A buy executed this morning was not owned at the previous close. The
        # first reference is this evening's verified observation, not the bid's.
        for s in buys:
            self._held_reports.pop(s, None)

    def _review(self, book, market, menu, checkpoint):
        if len(book.days) > 1 and book.days[-2] != menu.previous_day:
            raise ValueError("nonconsecutive holding observations")
        for s in sorted(book.holdings):
            if s in self.live:
                continue
            label = market.industry(s)
            if label != self._labels[s]:
                self.changes.append((market.day, s, label))
                self._labels[s] = label
            prior = self._held_reports.pop(s, None)
            if label not in annual.ORDINARY:
                book.audit["review_other_industry"] += 1
                continue
            item = _visible(menu, s)
            if item is not None:
                self._held_reports[s] = item
            reason = transition(menu, s, prior, item)
            book.audit["review_"+reason] += 1
            if reason != "transition":
                continue
            key = s, item.year
            if key in self._used:
                raise ValueError("repeated first appearance of a spent report")
            self._used.add(key)
            evidence = dict(
                industry=label, previous_close=menu.previous_day, previous=prior.evidence(),
                report=item.evidence(), causes=causes(item),
            )
            self._start(book, market.day, s, self.sell, evidence, checkpoint)

    def prefix(self):
        return dict(
            super().prefix(), industries=self._labels, industry_changes=self.changes,
            spent=sorted(self._used),
        )

    def finish(self, book):
        if len(self._used) != len(self.events):
            raise ValueError("unreconciled transition signals")
        return dict(super().finish(book), industry_changes=self.changes)
