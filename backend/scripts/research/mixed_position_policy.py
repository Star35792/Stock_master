"""Close-only target policies for the mixed portfolio. No execution or separate cash budget."""

from collections import Counter
from decimal import Decimal as D
from itertools import chain

from scripts.research import mixed_cash_orders as orders

VERSION = "mixed_position_policy_v1"
POLICIES = ("base", "fee", "industry")
FEE_BPS = D(15)


def _topups(plan, market, holdings, stress, audit, tariffs):
    """Filter only the planned increment. A later reservation or fill can be smaller."""
    examined = skipped = 0
    for s, target in plan.items():
        held = holdings.get(s, 0)
        if not held or target.shares <= held:
            continue
        examined += 1
        quote = orders.quote(
            stress, s, market.day, "buy", market.mark(s), target.shares-held, tariffs=tariffs,
        )
        # Do not round the threshold to cents. Both fee schedules use the same 15 bp reference.
        if quote.commission*10000 > quote.amount*FEE_BPS:
            plan[s] = orders.Target(held, target.weight)
            skipped += 1
    audit["fee_topups"] += examined
    audit["fee_skipped"] += skipped
    return plan


def _rounds(market, retained):
    """Stable occurrence number in the entire post-retention queue, before affordability."""
    seen = Counter()
    levels = []
    for pick in retained:
        label = pick.industry
        if (
            not isinstance(label, str) or not label or label != label.strip()
            or label != market.industry(pick.symbol)
        ):
            raise ValueError("unverified industry for portfolio ordering")
        level = seen[label]
        if level == len(levels):
            levels.append([])
        levels[level].append(pick)
        seen[label] += 1
    return tuple(chain.from_iterable(levels))


def targets(
    policy, picks, multipliers, market, holdings, equity, stress, audit, *, tariffs=orders.TARIFFS,
):
    """Return share targets, preserving the account's sizing, fees, caps and order model."""
    if policy not in POLICIES:
        raise ValueError("unexpected mixed position policy")

    def baseline(counter):
        return orders.targets(
            market, "blend", picks, holdings, equity, stress, counter, multipliers=multipliers,
            tariffs=tariffs,
        )

    if policy == "base":
        return baseline(audit)
    if policy == "fee":
        return _topups(baseline(audit), market, holdings, stress, audit, tariffs)

    retained = orders.rank.prioritize("blend", picks, holdings)
    queue = _rounds(market, retained)
    if queue == retained:
        before = after = baseline(audit)
    else:
        before = baseline(Counter())
        # The original global top-16 preference has already run. Never apply it twice.
        after = orders.targets(
            market, "immediate", queue, holdings, equity, stress, audit, multipliers=multipliers,
            tariffs=tariffs,
        )
    audit["industry_reordered"] += queue != retained
    audit["industry_targets_changed"] += before != after
    audit["industry_order_only"] += before == after and tuple(before) != tuple(after)
    audit["industry_sectors_before"] += len({market.industry(s) for s in before})
    audit["industry_sectors_after"] += len({market.industry(s) for s in after})
    return after
