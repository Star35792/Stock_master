"""Declared controls for attribution, cadence and fresh 756-session ETF accounts."""

from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

from app.backtest import TargetWeightSignal
from scripts.research import (
    challenge_small_etf_mix as mix,
    small_etf_account as book,
    small_etf_market as m,
)
from scripts.research.challenge_small_stock_drawdown import read_archive

ARCHIVE = "20261228-0746-small-etf-reconciled.json"
CHECKSUM = "ec5d50a21b6731d0cd69122f5ffe39f5437331f1b57a1c57df5ab010e1663ce1"
STEP, SLOW = 20, 60
DYNAMIC, STATIC, HOLD = "dynamic", "static", "hold"
CORE = (DYNAMIC, STATIC, "slow", "static_slow", HOLD)
EXCLUDE = {"without_stock": 0, "without_bond": 1, "without_gold": 2}
BOND = "bond75"
EXTRA = (BOND, *EXCLUDE)
FRESH = (*CORE, BOND)
RULES = (*CORE, *EXTRA)
EXPECTED = {
    "extended": {
        "plans": 380,
        "schedule_sha256": "dd818bca8adf75a450fe33830830ed2631208e15e1ad847238f2b0efc849b50f",
        "fresh": 123,
        "fresh_sha256": "a6a1e4998f2f400c0a8f1bcbec7fabd2a0e9fdfca8aa89aa125c2d69e40c34f5",
        "initial_sha256": "116d791e61af8bef4093c45bcc70cadb2584a1f7ba89156b1340121e1633810e"
    },
    "matched": {
        "plans": 380,
        "schedule_sha256": "744c6103cd5539aad352f33ec9f0d4f0e14267a113e2cb6c7fd3bf59e33a202c",
        "fresh": 73,
        "fresh_sha256": "ae207ee86eb26ef46d7c4ee9742f551692e63061c2298e4d22f82ef5a19a13ac",
        "initial_sha256": "f0e483a009fe6cd7b55347cb1315dd778c1959e83d4041b28619d242e8de534d"
    }
}


def source():
    reference = read_archive((Path("data/backtests")/ARCHIVE).read_bytes(), CHECKSUM)
    data, weights, evidence = mix.registered()
    if any(reference[k] != v for k, v in mix.PROOF.items()):
        raise ValueError("inconsistent registered fund data")
    if roster(data, weights) != EXPECTED:
        raise ValueError("changed ETF allocation or cohort timeline")
    return data, weights, evidence, reference


def active(days, offset, rule):
    if (
        rule not in RULES or type(offset) is not int
        or not 0 <= offset < min(len(days), STEP if rule in EXTRA else SLOW)
    ):
        raise ValueError("unregistered fund comparison")
    if rule == HOLD:
        return [days[offset]]
    return days[offset::SLOW if rule in ("slow", "static_slow") else STEP]


def aim(rule, initial, current):
    if rule in (STATIC, "static_slow", HOLD):
        return initial
    if rule in (DYNAMIC, "slow"):
        return current
    if rule == BOND:
        return D(), m.BUDGET, D()
    if rule in EXCLUDE:
        return tuple(D() if j == EXCLUDE[rule] else w for j, w in enumerate(current))
    raise ValueError("unregistered ETF weights")


def schedule(t, weights, offset, rule):
    days = active(t.days, offset, rule)
    initial = weights[days[0]]
    signals = []
    for d in days:
        target = aim(rule, initial, weights[d])
        if (
            len(target) != len(m.SYMBOLS) or min(target) < 0
            or sum(target) > m.BUDGET + D("1e-20")
            or rule not in EXCLUDE and abs(sum(target)-m.BUDGET) > D("1e-20")
        ):
            raise ValueError("changed registered ETF targets")
        signals.extend(
            TargetWeightSignal(d, s, w) for s, w in zip(m.SYMBOLS, target, strict=True)
        )
    # A fresh window ends at its own last close. Open receivables retain their value.
    return replace(t, calendar=t.days, signals=signals)


def period(data, weights, start, mode, end=None):
    return book.tape(
        data, weights, start=start, end=end, offset=0, rule="inverse", mode=mode,
    )


def fresh_periods(data, start):
    days = data.days[data.days.index(start):]
    return [(days[i], days[i+mix.WINDOW-1]) for i in mix.windows(len(days))]


def roster(data, weights):
    """Commit every first allocation and cohort start, including dates with zero fills."""
    result = {}
    for label, start in mix.STARTS.items():
        t = period(data, weights, start, "base")
        joined = []
        for offset in range(SLOW):
            for rule in (*CORE, *(EXTRA if offset < STEP else ())):
                signals = schedule(t, weights, offset, rule).signals
                joined.append((offset, rule, m.replay.digest(signals)))
        periods = fresh_periods(data, start)
        result[label] = dict(
            plans=len(joined), schedule_sha256=m.replay.digest(joined),
            fresh=len(periods), fresh_sha256=m.replay.digest(periods),
            initial_sha256=m.replay.digest([(d, weights[d]) for d in t.days[:SLOW]]),
        )
    return result


if __name__ == "__main__":
    source()
    print(EXPECTED)
