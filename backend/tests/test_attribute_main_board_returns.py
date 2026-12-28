from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.backtest.engine import EquitySnapshot
from scripts.research import attribute_main_board_returns as study

DAYS = [date(2020, i, 1) for i in range(1, 6)]
CASH = study.small.CASH


def fixture():
    points = [
        EquitySnapshot(d, CASH-v, v, CASH)
        for d, v in zip(DAYS, (D(), CASH/2, CASH, D(), CASH), strict=True)
    ]
    values = [CASH]*len(DAYS)
    row = dict(
        month_ends=values, total=D(), drawdown=D(), equity_sha256=study.replay.digest(values),
    )
    return points, row


def analysis(points, row):
    return study.diagnostic(
        points, row, DAYS, [D(), D("0.50"), D("0.10"), D("-0.20"), D(1)],
        study.splits(DAYS, 2), list(range(5)),
    )


def test_lagged_index_does_not_earn_the_opening_or_terminal_position_move():
    points, row = fixture()
    info = analysis(points, row)
    assert info["mean_lag"] == D("0.375")
    assert info["lagged"] == dict(total=D("-0.16"), drawdown=D("-0.20"))
    assert info["lagged_blocks"] == [
        dict(total=D(0), drawdown=D(0)),
        dict(total=D("0.05"), drawdown=D(0)),
        dict(total=D("-0.2"), drawdown=D("-0.2")),
    ]
    assert info["fixed"]["total"] > 0 and not info["strategy_blocks"][0]["total"]
    assert info["without_best"]["removed"] == [0, 1, 2]


@pytest.mark.parametrize("case", ["cash", "price", "date", "length", "start", "hash", "end"])
def test_inconsistent_account_exposure_or_replay_blocks_comparison(case):
    points, row = fixture()
    if case == "cash":
        points[2] = EquitySnapshot(DAYS[2], -D(1), CASH+1, CASH)
    elif case == "price":
        points[2] = EquitySnapshot(DAYS[2], D(2), CASH, CASH)
    elif case == "date":
        points.reverse()
    elif case == "length":
        points.pop()
    elif case == "start":
        points[0] = EquitySnapshot(DAYS[0], D(), CASH, CASH)
    elif case == "hash":
        row["equity_sha256"] = "other"
    else:
        row["month_ends"][2] += 1
    with pytest.raises(ValueError):
        analysis(points, row)


@pytest.mark.parametrize("first, weight", [("0.1", "0"), ("0", "-0.1"), ("0", "1.1")])
def test_reference_never_leverages_or_uses_prior_overnight_return(first, weight):
    with pytest.raises(ValueError):
        study.compound([D(first)], [D(weight)])


def test_disjoint_windows_and_prior_close_at_drawdown_boundary():
    days = [DAYS[0] + timedelta(days=i) for i in range(2210)]
    spans = study.splits(days)
    assert spans[:2] == [(0, 50), (50, 290)]
    assert spans[-1] == (1970, 2210)
    assert [i for a, b in spans for i in range(a, b)] == list(range(2210))
    items = study.sections([CASH, CASH*2, CASH, CASH], [(0, 2), (2, 4)])
    assert items[1] == dict(total=D("-0.50"), drawdown=D("-0.50"))


def test_remove_same_months_even_when_the_reference_wins_in_a_different_month():
    values = [CASH, CASH*2, CASH, CASH*2, CASH*4]
    index = [CASH, CASH, CASH*2, CASH, CASH]
    result = study.discard_best(values, index, list(range(5)))
    assert result == dict(removed=[1, 3, 4], strategy=D("-0.5"), lagged=D(1))


def test_stop_if_an_incomplete_prior_path_changes():
    empty = {"accounts": [], "calendar_sha256": study.replay.digest(DAYS)}
    prior = {"periods": {"recent": empty}}
    failed = dict(blocked="unknown")
    current = {"periods": {"recent": dict(empty, accounts=[
        dict(interval=60, offset=0, name="trend", mode="base", row=failed),
    ])}}
    key = (60, 0, "trend", "base")
    states = {key: SimpleNamespace(outcome=lambda *_: failed)}
    assert study.observed("recent", DAYS, states, prior, current)[key] == failed
    assert analysis([], failed) == dict(blocked=True)
    states[key].outcome = lambda *_: {"blocked": "different"}
    with pytest.raises(ValueError, match="settlement"):
        study.observed("recent", DAYS, states, prior, current)


def test_no_reference_read_if_account_verification_fails(monkeypatch):
    monkeypatch.setattr(study, "replay_windows", lambda *_: (None, None, DAYS, {"x": (DAYS, {})}))

    def reject(*args):
        raise ValueError("mismatch")

    monkeypatch.setattr(study, "observed", reject)
    monkeypatch.setattr(study.reference, "controls", lambda **_: pytest.fail("early benchmark"))
    with pytest.raises(ValueError, match="mismatch"):
        study.run()


def test_activity_distinguishes_no_target_and_positive_target_without_fill():
    dates = [DAYS[0] + timedelta(days=i) for i in range(64)]
    # The first decision has a positive budget and the second closes the portfolio.
    # Its execution is delayed by one more day.
    budgets = [(dates[0], D("0.5"), 1, 0), (dates[60], D(0), 1, 0)]
    daily = []
    for i, d in enumerate(dates):
        v = CASH/2 if 2 <= i <= 61 else D()
        daily.append(EquitySnapshot(d, CASH-v, v, CASH))
    book = SimpleNamespace(budgets=budgets, daily=daily)
    value = study.activity(book, dates, 0, dict(flat_days=4))
    assert value == dict(
        initial=1, requested_flat=1, zero_flat=2, exit_held=1, active_exposure=D(30)/63,
    )
    with pytest.raises(ValueError, match="unattributed"):
        study.activity(book, dates, 0, dict(flat_days=3))
    with pytest.raises(ValueError, match="clock"):
        study.activity(book, dates, 1, dict(flat_days=4))
