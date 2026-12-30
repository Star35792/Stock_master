"""The strategy is fed the same dated factors used by the reference price replay."""

from decimal import Decimal as D

import pytest

from scripts.research import income_factor_panel as factors
from tests import test_main_board_price_panel as history

panel = factors.stocks.panel


def _actual(future):
    # _actual changes sequence 82, the 62nd session after this fixture's warmup.
    with history.fixture.market(8, sessions=62) as (con, days, catalog):
        history._actual(con, future=future)
        _, report, tape = history._sample(con, days, catalog, days[60])
        seen = {}

        def observe(day, stocks, inputs, trends, frames):
            row = frames[history.code(1)]
            assert tuple(row) == con_lookup[day]
            assert row.momentum_20 == trends[history.code(1)][0]
            seen[day] = factors.decide(day, stocks, inputs, frames)
            assert row.reversal_5 == -row.momentum_5
            assert row.liquidity_20 > 0
            with pytest.raises(TypeError):
                frames["new"] = row

        names = ",".join(factors.model.MarketFactors._fields)
        con_lookup = {
            d: tuple(values)
            for d, *values in con.execute(
                f"SELECT trade_date,{names} FROM panel WHERE symbol=?", [history.code(1)]
            ).fetchall()
        }
        assert report == panel._panel(
            con, days, catalog, tape, days[60], observe, selection_inputs=True, full_factors=True
        )
        assert list(seen) == days[60:]
        return seen


def test_all_sixteen_fields_are_dated_and_independent_of_future_prices():
    before = _actual(D(180))
    after = _actual(D(210))
    assert list(before.values())[:-1] == list(after.values())[:-1]
    assert list(before.values())[-1] != list(after.values())[-1]
    assert factors.evidence(before)["counts"]["complete"] == 0
    assert factors.evidence(after)["signal_sha256"] != factors.evidence(before)["signal_sha256"]


def test_changed_counts_and_truncated_market_inputs_cannot_silently_shrink_the_pool():
    frame = _actual(D(180))
    day = min(frame)
    with pytest.raises(ValueError, match="coverage"):
        factors.evidence({day: frame[day]._replace(complete=10)})
    with pytest.raises(ValueError, match="pool"):
        factors.decide(day, (), {"A": object()}, {})
    with pytest.raises(ValueError, match="require"):
        next(panel._sections(None, [day], full_factors=True))
    with pytest.raises(ValueError, match="snapshot"):
        factors.prepare(None)
