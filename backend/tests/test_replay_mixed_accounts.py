from dataclasses import replace
from datetime import date, timedelta
from itertools import product
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_mixed_accounts as experiment


def test_matrix_is_exact_and_uses_real_delayed_starts(monkeypatch):
    experiment.verify_plan()
    grid = experiment.settings(experiment.ranks.NAMES)
    assert len(grid) == len(set(grid)) == 1760
    for name, days, supplement, stress in product(
        experiment.ranks.NAMES, (20, 60), (False, True), (False, True),
    ):
        matches = [x for x in grid if (
            x.name, x.interval, x.supplemental, x.stress,
        ) == (name, days, supplement, stress)]
        assert [s.offset for s in matches] == list(range(0, 60, 3))
        assert replace(matches[0], offset=57) == matches[-1]
    monkeypatch.setattr(experiment.pairs, "REQUIRED", 10)
    with pytest.raises(ValueError, match="unreviewed"):
        experiment.verify_plan()


@pytest.mark.parametrize("personal", [False, True])
def test_joint_run_keeps_calendar_resets_separate_and_verifies_end_sources(monkeypatch, personal):
    calls, dates, counts = [], [], []
    days = [date(2021, 1, 1)+timedelta(days=i) for i in range(1440)]
    fake = Row(
        days=days, panel=dict.fromkeys(days, {}), tape=dict.fromkeys(days, ([], {})),
        verify=lambda: calls.append("status"), verify_derived=lambda: calls.append("derived"),
        proof={},
    )
    issuer = Row(sha256=experiment.PRICE_PROOF)
    monkeypatch.setattr(experiment.distribution, "load_distribution", lambda: issuer)
    monkeypatch.setattr(experiment, "asdict", lambda x: {})
    monkeypatch.setattr(experiment.venue, "batches", lambda *a, **kw: [
        Row(days=days[:330], day=lambda d: d, proof={}),
        Row(days=days[330:], day=lambda d: d, proof={}),
    ])

    class Path:
        failure = None

        def __init__(self):
            self.dates = []

        def step(self, d, q):
            self.dates.append(d)

    class Alternate(experiment.ledger.Book):
        tariffs = experiment.orders.HUAXIN

    scenario = Alternate if personal else None

    def make(h, names, *, trace, book_class=None):
        assert book_class is scenario
        counts.append(trace)
        return [Path() for _ in range(160)]

    def finish(books, calendar, names):
        assert all(book.dates == calendar for book in books)
        dates.append(calendar)
        return {}

    monkeypatch.setattr(experiment, "accounts", make)
    monkeypatch.setattr(experiment, "summarize", finish)
    result = experiment.replay(
        fake, names=("old",), queues=lambda *a: {"old": ()}, book_class=scenario,
        proof={"tariff": "huaxin" if personal else "legacy"},
    )
    costs = experiment.orders.HUAXIN if personal else experiment.orders.TARIFFS
    assert result["costs"] == [x.contract() for x in costs]
    with pytest.raises(ValueError, match="fee label"):
        experiment.replay(
            fake, names=("old",), queues=None, book_class=scenario,
            proof={"tariff": "legacy" if personal else "huaxin"},
        )
    assert len(result["windows"]) == 6 and dates[-1] == days
    assert all(len(ds) == 240 for ds in dates[:-1])
    assert sum(dates[:-1], []) == days and calls == ["derived", "status"]
    assert counts == [True, False, False, False, False, False, True]


def test_market_identity_mismatch_prevents_loading_account_inputs(monkeypatch):
    monkeypatch.setattr(experiment.distribution, "load_distribution", lambda: Row(sha256="wrong"))
    with pytest.raises(ValueError, match="issuer"):
        experiment.replay(None, names=("old",), queues=None, proof={})
