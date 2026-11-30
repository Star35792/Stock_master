from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from scripts.research.challenge_etf_overlapping_windows import Window, nonoverlapping, summary


def sample(offset: int, spread: str, *, bought: bool = True, interest: str = "0") -> Window:
    start = date(2020, 1, 1) + timedelta(days=offset)
    benchmark = Decimal(100000)
    return Window(offset, start, start + timedelta(days=252), benchmark + Decimal(spread),
                  benchmark, Decimal(interest), Decimal("0.01"), bought, interest != "0")


def test_nonoverlap_chains_keep_every_start_and_hold_out_endpoints():
    rows = [sample(offset, "0") for offset in (0, 20, 240, 260, 280)]
    groups = nonoverlapping(rows, 252)

    assert [[row.offset for row in group] for group in groups] == [[0, 260], [20, 280], [240]]
    other = replace(rows[0], through=rows[3].review)
    with pytest.raises(ValueError, match="overlapping"):
        nonoverlapping([other, rows[3]], 252)


def test_window_counts_keep_ties_unfilled_and_natural_transfer_uplift_separate():
    rows = [sample(0, "0", bought=False), sample(1, "-4"), sample(2, "2", interest="3")]
    stats = summary(rows)

    assert stats["windows"] == 3
    assert stats["beat_deposit"] == stats["ties"] == stats["losses"] == 1
    assert stats["unfilled"] == stats["redeposited"] == 1
    assert stats["win_count_without_redeposit"] == 0
    assert stats["median_redeposit_interest_where_used"] == Decimal(3)
