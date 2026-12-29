"""Paired equity rankings and continuous ETF breadth budgets. Research only."""

import gzip
import json
from decimal import ROUND_HALF_EVEN, Decimal as D, localcontext
from hashlib import sha256
from pathlib import Path

from scripts.research import (
    industry_etf_signals as funds,
    replay_mixed_followups as trial,
    replay_mixed_sources as second,
)

PLAN = "0a0faad"
VERSION = "mixed_etf_breadth_v1"
THIRD = "20261228-1358-mixed-price-reversal.json.gz"
PACKED = "577bca48c629c79ceab551fcd3b0a319b83284cb6ff45e7865b58693e86a7321"
BODY = "3fe3cb0eb9dc032a05484a066ec4451c5646887c7aa463335348caf42279ce18"
PANEL = "8b8b1f6b14d87015e518cb7deb627e326daaefe2c1b19858b1ee8ba49f61b55f"
NAMES = (
    "old", "core", "risk_core", "core_breadth", "core_combo",
    "inc_stocks", "income", "inc_risk", "inc_breadth", "inc_combo",
)


def third_control():
    blob = (Path("data/backtests")/THIRD).read_bytes()
    if sha256(blob).hexdigest() != PACKED:
        raise ValueError("unexpected factor archive")
    raw = gzip.decompress(blob)
    if sha256(raw).hexdigest() != BODY:
        raise ValueError("unexpected factor contents")
    data = json.loads(raw)
    if (
        data["rules"]["panel_sha256"] != PANEL or data["version"] != trial.FACTORS
        or data["plan"] != trial.PLAN or data["rules"]["control"] != trial.BODY
        or data["scale_witness"] != second.scale_audit.HASH
    ):
        raise ValueError("unverified factor control")
    return data


def counts(panel):
    """All signal-eligible observations, before queue priority, price or seat constraints."""
    if not panel.keys() <= funds.INDUSTRIES.keys():
        raise ValueError("unknown fund in the breadth panel")
    return len(panel), sum(x.momentum > 0 for x in panel.values())


def queues(rows, ids, panel, extra):
    candidates = trial.queues(rows, ids, panel, extra)
    a, b = candidates["core"], candidates["income"]
    n, k = counts(panel)
    etfs = tuple(x for x in a.picks if x.source == "fund")
    if (
        len(etfs) != k or tuple(x for x in b.picks if x.source == "fund") != etfs
        or second.DAILY != D(".01")
    ):
        raise ValueError("ETF universe or volatility rule changed")
    # Reuse the original volatility budget without recomputing from rounded scores.
    v = second.queues(rows, ids, panel)["risk_core"]
    if v.picks != a.picks or v.multipliers.keys() != {x.symbol for x in etfs}:
        raise ValueError("risk and breadth candidates disagree")
    width = D(k)/n if n else D(0)
    equal = dict.fromkeys(v.multipliers, width)
    combo = {symbol: width*mult for symbol, mult in v.multipliers.items()}
    choices = second.Choices
    return dict(
        old=candidates["old"], core=a, risk_core=v,
        core_breadth=choices(a.picks, equal), core_combo=choices(a.picks, combo),
        inc_stocks=choices(extra["income"]), income=b, inc_risk=choices(b.picks, v.multipliers),
        inc_breadth=choices(b.picks, equal), inc_combo=choices(b.picks, combo),
    )


def check(result, baseline, third):
    trial.check(result, baseline)
    trial.check(result, third)
    for ref, name in ((baseline, "risk_core"), (third, "income")):
        for live, saved in zip(
            [result["continuous"], *result["windows"]],
            [ref["continuous"], *ref["windows"]], strict=True,
        ):
            rows = second._arm(live, name)
            if len(rows) != 160 or second._normalized(rows) != second._arm(saved, name):
                raise ValueError(f"non-reproducible breadth control: {name}")


def _run(h, selected, proof, *, progress=None):
    """Reuse only a complete, verified in-memory panel, never a saved future portfolio."""
    trial._verify_shortlists(h, selected, proof)
    if trial.stock.digest(proof) != PANEL:
        raise ValueError("factor panel differs from the registered control")
    days = h.days[-trial.study.venue.SAMPLE:]
    width = [(d, *counts(h.panel[d])) for d in days]
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        result = trial.study.replay(
            h, names=NAMES, queues=queues, book_class=second.Book,
            extra_stocks=selected, progress=progress,
            proof=dict(
                version=VERSION, plan=PLAN, primary="inc_combo", interval=60,
                original=trial.BODY, factors=BODY, panel_sha256=PANEL, budget=second.DAILY,
                daily_counts=width, counts_sha256=trial.stock.digest(width),
            ),
        )
    trial._verify_shortlists(h, selected, proof)
    if (
        trial.stock.digest(proof) != PANEL
        or width != [(d, *counts(h.panel[d])) for d in days]
    ):
        raise ValueError("changed breadth evidence during replay")
    check(result, trial.controls(), third_control())
    result.update(
        version=VERSION, plan=PLAN, original_plan=trial.study.PLAN,
        automatic_promotion=False, scale_witness=second.scale_audit.HASH,
    )
    return result


def run(h=None, *, progress=None, panel_progress=None):
    h = h or trial.study.venue.history(trial.study.load_market())
    return _run(h, *trial.stock.build(h, progress=panel_progress), progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
