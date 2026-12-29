"""Apply the same three documented non-subscriptions to the stock-priority comparison."""

import json

from scripts.research import (
    replay_mixed_breadth_rights as origin,
    replay_mixed_priority as priority,
)

VERSION = "mixed_priority_declined_rights_v1"
ORIGINAL = "20261228-1429-mixed-stock-priority.json.gz"
PACKED = "997d36296390b7394d4167c43db3a4c5b1358f1a0bd25c00411b4f61c18a7916"
BODY = "b9e6ab7b994c9e23b9dfcf21c7f2e8e7d0403e4dc02a52ae21f34bb49c1ae4cc"
EXPECTED = {
    (0, "600030.SH"): 265, (0, "601916.SH"): 4,
    (2, "600030.SH"): 32, (3, "601916.SH"): 24,
}


def _check(result, h, selected, panel, distribution):
    breadth = origin.breadth
    days = h.days[-origin.replay.venue.SAMPLE:]
    width = [(d, *breadth.counts(h.panel[d])) for d in days]
    rules = dict(
        version=priority.VERSION, plan=priority.PLAN, primary="first_combo", baseline="inc_combo",
        interval=60, control=origin.BODY, panel_sha256=breadth.trial.stock.digest(panel),
        counts_sha256=breadth.trial.stock.digest(width), parents=priority.PARENTS.copy(),
    )
    return origin._validate(result, h, selected, panel, distribution, BODY, priority, rules)


def _run(h, selected, panel, *, progress=None):
    return origin._recover(
        h, selected, panel, progress, original=origin._open(ORIGINAL, PACKED, BODY),
        check=_check, study=priority, book=priority.Book, expected=EXPECTED,
        body=BODY, version=VERSION, plan=priority.PLAN,
    )


def run(h=None, *, progress=None, panel_progress=None):
    h = h or priority.study.venue.history(priority.study.load_market())
    selected, panel = priority.breadth.trial.stock.build(h, progress=panel_progress)
    return _run(h, selected, panel, progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
