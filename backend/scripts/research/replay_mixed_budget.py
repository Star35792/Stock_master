"""Two allocations of one contemporaneous core ETF budget. No order or cash sharing."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from statistics import mean

from app.backtest.stock_scenario import UnsettledStockAction
from scripts.research import replay_mixed_followups as follow

second, study = follow.second, follow.study
orders, ledger = study.orders, study.ledger
digest = ledger.replay.digest
VERSION = "mixed_equal_fund_budget_v1"
PLAN = "926d585"
CONTROLS = ("old", "core", "risk_core")
FIXED = ("risk_fixed", "flat_fixed")
NAMES = CONTROLS+FIXED
UNIT = D("1e-24")
FUNDS = ledger.funds.INDUSTRIES


@dataclass(frozen=True, slots=True)
class Allocation:
    """Order is core's target order. The two weight vectors are in ETF code order."""

    day: date
    picks: tuple
    symbols: tuple
    original: tuple
    risk: tuple
    flat: tuple
    remainder: int
    max_error: D

    def factors(self, name):
        if name not in FIXED:
            raise ValueError("unknown ETF allocation")
        units = self.risk if name == "risk_fixed" else self.flat
        return {s: UNIT*n for s, n in zip(self.symbols, units, strict=True)}

    @property
    def weight(self):
        return orders.SEAT*UNIT*sum(self.risk)


def allocate(day, targets, core, reduced):
    """Freeze only identities before reservation. Never copy reference quantities or cash."""
    by_symbol = {p.symbol: p for p in core.picks}
    rates = reduced.multipliers
    if (
        len(by_symbol) != len(core.picks) or core.picks != reduced.picks
        or not isinstance(rates, dict) or rates.keys() != (by_symbol.keys() & FUNDS.keys())
        or len(targets) > orders.SEATS or not targets.keys() <= by_symbol.keys()
        or any(v.weight != orders.SEAT or v.shares <= 0 for v in targets.values())
    ):
        raise ValueError("unverified core composition or multiplier set")
    picks = tuple(by_symbol[s] for s in targets)
    symbols = tuple(sorted(targets.keys() & FUNDS.keys()))
    raw = tuple(rates[s] for s in symbols)
    if not all(isinstance(x, D) and x.is_finite() and 0 < x <= 1 for x in raw):
        raise ValueError("invalid ETF signal multiplier")
    with localcontext(prec=48, rounding=ROUND_HALF_EVEN):
        risk = tuple(int(x.quantize(UNIT)/UNIT) for x in raw)
        total, k = sum(risk), len(risk)
        quotient, rem = divmod(total, k) if k else (0, 0)
        flat = tuple(quotient+int(i < rem) for i in range(k))
        error = max((abs(x-u*UNIT) for x, u in zip(raw, risk, strict=True)), default=D())
        item = Allocation(day, picks, symbols, raw, risk, flat, rem, error)
        if (
            sum(flat) != total or error > UNIT/2 or any(not 0 < n*UNIT <= 1 for n in risk+flat)
            or any(abs(k*n-total) >= k for n in flat)
            or len(set(risk)) <= 1 and risk != flat
            or any(sum(orders.SEAT*m for m in item.factors(name).values()) != item.weight
                   for name in FIXED)
        ):
            raise ValueError("unreconciled or underflowed ETF budget")
        return item


def queues(rows, ids, funds):
    choices = second.queues(rows, ids, funds)
    return {name: choices[name] if name in CONTROLS else choices["core"] for name in NAMES}


class _Reference(second.Book):
    """Run the original core account first on each session, including failed paths."""

    current = allocation = finalized = None

    def step(self, market, candidates):
        self.current = self.allocation = None
        super().step(market, candidates)
        self.current = market.day

    def decision(self, market, candidates, equity):
        targets = super().decision(market, candidates, equity)
        if targets is not None:
            self.allocation = allocate(
                market.day, targets, candidates["core"], candidates["risk_core"],
            )
        return targets

    def outcome(self, expected):
        row = super().outcome(expected)
        self.finalized = expected, row.get("blocked")
        return row


class _Fixed(ledger.Book):
    """Recompute shares in this account. A later reference fill cannot change a decision."""

    def __init__(self, setup, market, reference, *, trace=False):
        super().__init__(setup, market, trace=trace)
        if setup.name not in FIXED or replace(setup, name="core") != reference.setup:
            raise ValueError("unmatched reference account")
        self.reference = reference
        self.records = []

    def decision(self, market, candidates, equity):
        # This hook runs after our own frozen orders, settlement and mark. Even a reference
        # error discovered at this close cannot veto this morning's independent orders.
        ref = self.reference
        if ref.current != market.day:
            raise ValueError("core and follower clocks are not aligned")
        if ref.failure:
            raise UnsettledStockAction(f"blocked core reference: {ref.failure}")
        item = ref.allocation
        elapsed = len(self.days)-1-self.setup.offset
        due = elapsed >= 0 and elapsed % self.setup.interval == 0
        if (
            ref.days[-1] != market.day or len(ref.days) != len(self.days)
            or due != (item is not None) or due and item.day != market.day
        ):
            raise ValueError("missing, stale or off-schedule reference decision")
        if not due:
            return None
        factors = item.factors(self.setup.name)
        # 'immediate' is the existing identity order and unit multiplier, not a different
        # execution clock. It suppresses a second holdings-priority sort in targets().
        plan = orders.targets(
            market, "immediate", item.picks, self.holdings, equity, self.setup.stress,
            self.audit, multipliers=factors,
        )
        names = tuple(p.symbol for p in item.picks)
        if (
            tuple(plan) != tuple(s for s in names if s in plan)
            or any(t.weight != orders.SEAT*factors.get(s, 1) for s, t in plan.items())
        ):
            raise ValueError("reordered, substituted or reweighted target")
        fund = stock = D()
        for s, t in plan.items():
            target = market.mark(s)*t.shares
            if s in FUNDS:
                fund += target
            else:
                stock += target
        shares = tuple((s, t.shares) for s, t in plan.items())
        self.records.append((item, shares, stock/equity, fund/equity))
        return plan

    def _summary(self):
        if not self.records or len(self.records) != self.audit["decisions"]:
            raise ValueError("incomplete decision history")
        records = self.records
        frames = [r[0] for r in records]
        common = dict(
            decisions=len(frames), no_fund=sum(not x.symbols for x in frames),
            one_fund=sum(len(x.symbols) == 1 for x in frames),
            dispersed=sum(len(set(x.risk)) > 1 for x in frames),
            different=sum(x.risk != x.flat for x in frames),
            remainder_days=sum(x.remainder > 0 for x in frames),
            max_rounding_error=max(x.max_error for x in frames),
            nominal_fund_weight=mean(x.weight for x in frames),
            schedule_sha256=digest([
                (x.day, tuple(p.symbol for p in x.picks), x.symbols, x.original, x.risk, x.flat)
                for x in frames
            ]),
        )
        return dict(
            common=common, targets_sha256=digest([(x.day, t) for x, t, _, _ in records]),
            smaller_plans=sum(len(t) < len(x.picks) for x, t, _, _ in records),
            stock_target=mean(s for _, _, s, _ in records),
            fund_target=mean(f for _, _, _, f in records),
        )

    def outcome(self, expected):
        if not self.reference.finalized or self.reference.finalized[0] != expected:
            raise ValueError("reference must finish the same window first")
        row = super().outcome(expected)
        reason = self.reference.finalized[1]
        if reason:
            if "blocked" not in row:
                # A reference may fail only when the last suspension claim is checked.
                row = {k: row[k] for k in (
                    "name", "interval", "offset", "supplemental", "stress", "first_signal",
                )}
                row.update(
                    blocked=f"blocked core reference: {reason}", completed_closes=len(self.days),
                )
            row["reference_blocked"] = reason
        if "blocked" not in row:
            row["budget"] = self._summary()
        return row


class _Accounts:
    """Bind each follower once while the engine constructs one contiguous account grid."""

    def __init__(self):
        self.unbound = {}

    def __call__(self, setup, market, *, trace):
        if setup.name in ("old", "risk_core"):
            return second.Book(setup, market, trace=trace)
        key = replace(setup, name="core")
        if setup.name == "core":
            if key in self.unbound:
                raise ValueError("unconsumed reference from an earlier window")
            ref = _Reference(setup, market, trace=trace)
            self.unbound[key] = ref, set(FIXED)
            return ref
        if key not in self.unbound or setup.name not in self.unbound[key][1]:
            raise ValueError("missing or duplicate budget follower")
        ref, waiting = self.unbound[key]
        waiting.remove(setup.name)
        if not waiting:
            del self.unbound[key]
        return _Fixed(setup, market, ref, trace=trace)


def _differences(window):
    by_config = {}
    for row in window["accounts"]:
        key = tuple(row[k] for k in ("interval", "offset", "supplemental", "stress"))
        by_config.setdefault(key, {})[row["name"]] = row
    for group in by_config.values():
        left, right = (group[k] for k in FIXED)
        reason = group["core"].get("blocked")
        if any(row.get("reference_blocked") != reason for row in (left, right)):
            raise ValueError("unreported reference failure")
        if "blocked" in left or "blocked" in right:
            continue
        a, b = left["budget"], right["budget"]
        if a["common"] != b["common"]:
            raise ValueError("different nominal budgets or reference paths")
        if not a["common"]["different"] and (
            {k: v for k, v in left.items() if k not in ("name", "vs_flat")}
            != {k: v for k, v in right.items() if k != "name"}
        ):
            raise ValueError("identical assignments produced different accounts")
        left["vs_flat"] = dict(
            fund_target=a["fund_target"]-b["fund_target"],
            stock_target=a["stock_target"]-b["stock_target"],
            fund_exposure=left["fund_exposure"]-right["fund_exposure"],
            stock_exposure=left["stock_exposure"]-right["stock_exposure"],
        )


def check(result, source):
    follow.check(result, source)
    current = [result["continuous"], *result["windows"]]
    previous = [source["continuous"], *source["windows"]]
    for now, saved in zip(current, previous, strict=True):
        rows = second._arm(now, "risk_core")
        if len(rows) != 160 or second._normalized(rows) != second._arm(saved, "risk_core"):
            raise ValueError("non-reproducible control: risk_core")
        _differences(now)


def run(h=None, *, progress=None):
    """Return only after all 3,360 second-round control records have matched."""
    if second.DAILY != D(".01") or orders.SEAT != D(".125"):
        raise ValueError("changed ETF risk scale or seat size")
    h = h or study.venue.history(study.load_market())
    factory = _Accounts()
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = study.replay(
            h, names=NAMES, queues=queues, book_class=factory, progress=progress,
            proof=dict(
                plan=PLAN, control=follow.BODY, version=VERSION, daily=second.DAILY,
                reference="core", primary=FIXED[0], baseline=FIXED[1],
                interval=60, multiplier_unit=UNIT, rounding=ROUND_HALF_EVEN,
            ),
        )
        if factory.unbound:
            raise ValueError("incomplete set of reference accounts")
        check(result, follow.controls())
    result.update(
        version=VERSION, plan=PLAN, control_plan=second.PLAN, original_plan=study.PLAN,
        automatic_promotion=False, scale_witness=second.scale_audit.HASH,
    )
    return result
