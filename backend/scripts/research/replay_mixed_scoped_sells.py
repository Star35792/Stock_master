"""Compare the same predeclared daily sell rule on stocks, ETFs or both. Research only."""

import json
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from types import MappingProxyType

from scripts.research import (
    mixed_conditional_account as fixed,
    replay_mixed_breadth as breadth,
    replay_mixed_breadth_rights as origin,
)

PLAN = "3304d2c"
VERSION = "mixed_scoped_fixed_sells_v1"
PRICE_ARCHIVE = "20261228-1352-mixed-conditional.json.gz"
PRICE_PACKED = "ccbd77ac6f38fc9d3acaeda3f0346980805c83d2c53783eda33822e1ad57c25e"
PRICE_BODY = "77cfcece245e683da534c0cce0869d28027feddf08fef77142790e5df33b0e5f"
PRICE_CONTROLS = ("old", "core", "core_limit", "core_next")
BUDGET_CONTROLS = ("inc_stocks", "inc_combo")
VARIANTS = MappingProxyType({
    f"inc_{scope}_{mode}": (scope, mode)
    for scope in ("all", "stock", "fund") for mode in ("limit", "next")
})
NAMES = (*PRICE_CONTROLS, *BUDGET_CONTROLS, *VARIANTS)
BOTH = ("stock", "fund")
trial = breadth.trial
study = trial.study
digest = study.venue.replay.digest


def queues(rows, ids, funds, extra):
    """Only eligibility at this close enters the common ordering and original budget."""
    base = breadth.queues(rows, ids, funds, extra)
    return dict(
        old=base["old"], core=base["core"], core_limit=base["core"], core_next=base["core"],
        inc_stocks=base["inc_stocks"], inc_combo=base["inc_combo"],
        **dict.fromkeys(VARIANTS, base["inc_combo"]),
    )


def _kind(symbol):
    return "fund" if symbol in breadth.funds.INDUSTRIES else "stock"


class Book(fixed.Book):
    """Only the price monitor is scoped. Ordinary orders and corporate actions cover both."""

    def _policy(self, name):
        self.scope = None
        if name in PRICE_CONTROLS:
            return super()._policy(name)
        if name in BUDGET_CONTROLS:
            return "", None
        if name not in VARIANTS:
            raise ValueError("unexpected scoped sell scenario")
        self.scope, mode = VARIANTS[name]
        return mode, "close_not_above_trigger"

    def __init__(self, setup, market, *, trace=False):
        super().__init__(setup, market, trace=trace)
        if self.scope:
            self._counts["unmonitored"] = 0
            for kind in BOTH:
                for item in ("armed", "possible", "filled"):
                    self._counts[item+"_"+kind] = 0

    def _monitors(self, symbol):
        return self.scope in (None, "all") or self.scope == _kind(symbol)

    def _observe(self, market, s, n, trigger, buys, sells):
        previous = self._counts["armed"]
        super()._observe(market, s, n, trigger, buys, sells)
        if self.scope and self._counts["armed"] != previous:
            self._counts["armed_"+_kind(s)] += 1

    def _note(self, day, symbol, hit, reason, *values):
        super()._note(day, symbol, hit, reason, *values)
        if self.scope and reason in ("possible", "filled"):
            self._counts[reason+"_"+_kind(symbol)] += 1

    def outcome(self, expected):
        result = super().outcome(expected)
        if not self.scope or "blocked" in result:
            return result
        c = result["condition"]
        if (
            any(c[item] != sum(c[item+"_"+k] for k in BOTH)
                for item in ("armed", "possible", "filled"))
            or any(not c["filled_"+k] <= c["possible_"+k] <= c["armed_"+k] for k in BOTH)
            or self.scope == "all" and c["unmonitored"]
            or any(c["armed_"+k] for k in BOTH if self.scope not in ("all", k))
        ):
            raise ValueError("unreconciled scoped price evidence")
        c["scope"] = self.scope
        c["sha256"] = digest((VERSION, self.setup.name, self.scope, c["sha256"]))
        return result


def _rules(h, panel):
    days = h.days[-study.venue.SAMPLE:]
    width = [(d, *breadth.counts(h.panel[d])) for d in days]
    return dict(
        version=VERSION, plan=PLAN, primary="inc_all_limit", baseline="inc_combo", interval=60,
        selected=fixed.VERSION, rate=fixed.RATE, intraday_verified=False, variants=dict(VARIANTS),
        price_control=PRICE_BODY, budget_control=origin.BODY,
        panel_sha256=trial.stock.digest(panel),
        counts_sha256=trial.stock.digest(width),
    )


def _verify(result, previous, names):
    for field in ("data", "issuer", "capital", "fill_version", "book_version", "costs",
                  "metrics", "pairs_version", "intervals", "offsets"):
        if digest(result[field]) != digest(previous[field]):
            raise ValueError(f"scoped sell inputs changed: {field}")
    # 1352 did not load the additional stock panel. 1409 uses exactly this initial universe.
    for i, (a, b) in enumerate(zip(result["batches"], previous["batches"], strict=True)):
        if (
            any(str(a[k]) != str(b[k]) for k in ("start", "end", "sessions"))
            or (not i and names == BUDGET_CONTROLS or a["stock_universe"] == b["stock_universe"])
            and digest(a) != digest(b)
        ):
            raise ValueError("changed stock batch evidence")
    windows = [result["continuous"], *result["windows"]]
    prior = [previous["continuous"], *previous["windows"]]
    if len(windows) != 7:
        raise ValueError("missing scoped sell window")
    for now, saved in zip(windows, prior, strict=True):
        if now["calendar_sha256"] != saved["calendar_sha256"]:
            raise ValueError("changed scoped sell dates")
        for name in names:
            rows = trial.second._arm(now, name)
            if len(rows) != 160 or digest(rows) != digest(trial.second._arm(saved, name)):
                raise ValueError(f"non-reproducible scoped sell control: {name}")


def _run(h, selected, panel, *, progress=None):
    prices = origin._open(PRICE_ARCHIVE, PRICE_PACKED, PRICE_BODY)
    previous = origin.source()
    trial._verify_shortlists(h, selected, panel)
    proof = _rules(h, panel)
    if (
        fixed.RATE != D(".92") or fixed.NAMES != trial.SELL
        or prices["version"] != trial.PRICES or prices["plan"] != trial.PLAN
        or prices["rules"]["selected"] != fixed.VERSION
        or prices["rules"]["rate"] != str(fixed.RATE)
        or previous["version"] != breadth.VERSION or previous["plan"] != breadth.PLAN
        or proof["panel_sha256"] != breadth.PANEL
        or proof["counts_sha256"] != previous["rules"]["counts_sha256"]
    ):
        raise ValueError("unverified controls, fixed threshold or budget inputs")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=NAMES, queues=queues, book_class=Book,
            extra_stocks=selected, progress=progress, proof=proof,
        )
    _verify(result, prices, PRICE_CONTROLS)
    _verify(result, previous, BUDGET_CONTROLS)
    trial._verify_shortlists(h, selected, panel)
    if digest(_rules(h, panel)) != digest(result["rules"]):
        raise ValueError("changed stock or fund observations during replay")
    result.update(
        version=VERSION, plan=PLAN, original_plan=study.PLAN, automatic_promotion=False,
        scale_witness=trial.second.scale_audit.HASH,
    )
    return result


def run(h=None, *, progress=None, panel_progress=None):
    h = h or study.venue.history(study.load_market())
    return _run(h, *trial.stock.build(h, progress=panel_progress), progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
