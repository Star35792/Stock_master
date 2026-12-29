"""Isolated three-issue non-subscription paths for the asset-scoped fixed-sell comparison."""

import json

from scripts.research import replay_mixed_scoped_sells as scope

origin = scope.origin
VERSION = "mixed_scoped_sells_declined_rights_v1"
ORIGINAL = "20261228-1453-mixed-scoped-sells.json.gz"
PACKED = "35414beb7f6cc0dcc867b093ca3a7f3f70da2c70d4836dae8644a2fd8c32134f"
BODY = "e72730e0ba52c113cce7aa9e955f0931b24336c31b01477e4a563ab6b71ff088"
EXPECTED = {
    (0, "600030.SH"): 354,
    (0, "601916.SH"): 6,
    (2, "600030.SH"): 48,
    (3, "601916.SH"): 26,
}


class Book(scope.Book):
    """Include outstanding trigger evidence when comparing the two pre-event accounts."""

    def rights_prefix(self):
        if not self.mode:
            return None
        # The next opening replaces this day's scratch sets, but consumes the queue and watch.
        return dict(
            mode=self.mode, scope=self.scope, below=self._below_reason, free=self._free,
            watch=list(self._watch.items()), queued=list(self._queued.items()),
            counts=self._counts.copy(), reasons=self._reasons.copy(),
            journal=self._journal.hexdigest(), examples=self._examples[:],
        )


def _check(result, h, selected, panel, distribution):
    return origin._validate(
        result, h, selected, panel, distribution, BODY, scope, scope._rules(h, panel),
    )


def _run(h, selected, panel, *, progress=None):
    return origin._recover(
        h, selected, panel, progress, original=origin._open(ORIGINAL, PACKED, BODY),
        check=_check, study=scope, book=Book, expected=EXPECTED,
        body=BODY, version=VERSION, plan=scope.PLAN,
    )


def run(h=None, *, progress=None, panel_progress=None):
    h = h or scope.study.venue.history(scope.study.load_market())
    selected, panel = scope.trial.stock.build(h, progress=panel_progress)
    return _run(h, selected, panel, progress=progress)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
