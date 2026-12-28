from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import duckdb
import pytest

from scripts.research import (
    challenge_small_stock_downside as study,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
)

DAYS = [date(2025, 3, 3)+timedelta(days=i) for i in range(45)]
NAMES = [f"{600001+i}.SH" for i in range(18)]


def phase(i, parts, drawdown=D(".01"), *, missing=False):
    pieces = [D(x)/100 for x in parts]
    entry = dict(segment_contributions=pieces)
    return dict(
        offset=i, tests={
            m: dict(pairs={"AD": None if missing and m == "stress" else entry})
            for m in study.REQUIRED
        },
        accounts={m: dict(
            A=dict(total=D(), drawdown=D("-.20")),
            D=dict(total=sum(pieces), drawdown=D("-.20")+drawdown),
        ) for m in study.REQUIRED},
    )


def test_primary_comparison_is_paired_in_both_modes_and_excludes_the_largest_gain():
    invalid = phase(0, [80]*5, missing=True)
    first = phase(1, [-5, 3, 4, 5, 3])
    second = phase(2, [1, 0, 1, 2, 4])
    outcome = study.primary([invalid, first, second])
    assert outcome["offsets"] == [1, 2] and outcome["criteria_met"]
    assert outcome["stress"]["both"] == 2
    assert outcome["base"]["median_net"] == D(".09")
    assert outcome["base"]["excluding_top"] == D(".055")
    assert not study.primary([invalid])["criteria_met"]
    assert not study.primary([phase(1, [22, 0, 0, 0, 0])])["criteria_met"]
    flat = study.primary([
        phase(0, [20, ".002", ".002", "-.004", 0]),
        phase(1, [20, 0, 0, 0, 0]), phase(2, [20, 0, 0, 0, 0]),
    ])
    assert flat["base"]["excluding_top"] == 0
    assert not flat["criteria_met"]
    assert not study.primary([phase(1, [1]*5, D())])["criteria_met"]
    second["accounts"]["stress"]["D"]["drawdown"] = D("-.22")
    assert not study.primary([first, second])["criteria_met"]
    first["accounts"]["base"]["A"]["total"] = D(1)
    with pytest.raises(ValueError, match="main comparison"):
        study.primary([first])


def test_portfolio_comparison_tracks_actual_days_and_carried_peaks():
    book = Row(daily=[
        Row(total_equity=D(v), trade_date=d)
        for v, d in zip([57000, 52000, 54000, 53000, 50000], DAYS[:5], strict=True)
    ])
    row = dict(
        boundaries=[dict(day=x.trade_date, equity=x.total_equity) for x in book.daily],
        final=D(50000),
    )
    results = study.local_results(book, row)
    assert results[1]["drawdown"] == D(52000)/57000-1
    assert results[2]["drawdown"] == 0
    assert results[4]["profit"] == -3000
    assert study.shared([(), ("X",), ("X", "Y")], [(), (), ("X",)]) == dict(
        common=1, union=3, both_cash=1,
    )
    row["boundaries"][-1]["equity"] += 1
    with pytest.raises(ValueError, match="valuation"):
        study.local_results(book, row)


def test_common_four_group_interaction_is_a_difference_of_differences_per_phase():
    data = [
        dict(offset=i, accounts={
            m: {
                n: dict(total=D(t)/100, drawdown=D("-0.2"), same_trades_before_friction=D(t)/100)
                for n, t in zip(study.ARMS, values, strict=True)
            } for m in study.REQUIRED
        }) for i, values in enumerate([(1, 2, 5, 9), (0, 20, 20, 43), (2, 3, 4, 6), (9, 9, 9, 9)])
    ]
    data[-1]["accounts"]["stress"]["B"] = {"blocked": "unsupported distribution"}
    result = study.attribution(data)
    assert result["offsets"] == [0, 1, 2]
    assert result["base"]["total"]["interaction"] == D(".03")
    assert result["base"]["total"]["AB"] == D(".01")
    assert study.attribution(data[-1:])["stress"]["total"] is None


def test_union_includes_new_risk_names_original_names_and_live_orders():
    day = DAYS[0]
    plans = {
        "fixed50": {day: dict.fromkeys(NAMES[:8], D(".0625"))},
        "A": {day: dict.fromkeys(NAMES[1:9], D(".0625"))},
        "C": {day: dict.fromkeys(NAMES[8:16], D(".0625"))},
    }
    state = carry.Account("base")
    state.book.pending[NAMES[16]] = object()
    state.book.retry_sells[NAMES[17]] = 0
    selected = carry.requested(plans, [day], ["fixed50", "A", "C", "guard50"])
    assert selected[day] == set(NAMES[:16])
    assert [s.symbol for s in carry.needed(selected, [day], [state])] == NAMES


def market(con):
    quotes = {
        (s, d): Row(
            symbol=s, trade_date=d, security_type="stock", adjust_type="none",
            open=D(10), close=D(10), limit_up=D(11), limit_down=D(9), pre_close=D(10),
            is_suspended=False, special_treatment_status="normal",
            quality_status="trusted", is_suspect=False,
        ) for d in DAYS for s in NAMES
    }
    con.execute("ATTACH ':memory:' AS control; CREATE SCHEMA control.market")
    con.execute("""
        CREATE TABLE panel AS
        SELECT * FROM (SELECT unnest(?) AS symbol) CROSS JOIN (SELECT unnest(?) AS trade_date)
    """, [NAMES, DAYS])
    con.execute("""
        CREATE TABLE control.market.security_status_event AS
        SELECT *, 'normal' status, 'vendor' source_name, 1 batch_id FROM panel
    """)
    calendar = dict.fromkeys(NAMES, DAYS)
    audit = small.StatusAudit(con, calendar, {}, D(2), stored_quotes=quotes)
    inputs = small.replay.ReplayInputs(
        quotes, calendar, {}, {}, {d: {s: s for s in NAMES} for d in DAYS}, audit,
    )
    return inputs, audit.with_adjacent_closes(quotes, {}, DAYS)


def test_drift_receives_same_targets_and_no_future_cash_or_selection_feedback():
    grid = DAYS[::20]
    chosen = {d: tuple(NAMES[2*i:2*i+8]) for i, d in enumerate(grid)}
    plan = {d: dict.fromkeys(v, D(".0625")) for d, v in chosen.items()}
    records, rows = {}, {}
    with duckdb.connect() as con:
        data = market(con)
        for name in study.ARMS:
            account = study.Account("base", name=name, records=records)
            for i in range(0, 45, 9):
                block = DAYS[i:i+9]
                account.apply(con, data, block, {d: plan[d] for d in block if d in plan}, False)
            rows[name] = account.summary(DAYS, grid, [27, 44])
    for row in rows.values():
        assert row["targets_sha256"] == rows["A"]["targets_sha256"]
        assert row["same_trades_before_friction"] == 0
        assert row["costs"]["commission"] == 5*row["trades"]
    phase = {"accounts": {"base": rows}}
    result = study.diagnostics(phase, "base", records, dict.fromkeys(study.ARMS, chosen), grid)
    assert not records and result["pairs"]["AD"]["holdings"]["both_cash"] == 1
    assert result["pairs"]["AB"]["without_best_three"] == 0
    assert result["pairs"]["AD"]["segment_contributions"] == [0]*5


def test_drift_changes_adjustment_only_and_both_risk_universes_are_independent():
    grid = DAYS[::20]
    records, rows, baskets = {}, {}, {}
    with duckdb.connect() as con:
        data = market(con)
        for s in (NAMES[0], NAMES[8]):
            data[0].quotes[s, grid[1]].close = D("7.20")
        for name in study.ARMS:
            stocks = NAMES[:8] if name in "AB" else NAMES[8:16]
            baskets[name] = dict.fromkeys(grid, tuple(stocks))
            account = study.Account("base", name=name, records=records)
            for i in range(0, 45, 9):
                block = DAYS[i:i+9]
                weights = {d: dict.fromkeys(stocks, D(".0625")) for d in grid if d in block}
                account.apply(con, data, block, weights, False)
            rows[name] = account.summary(DAYS, grid, [27, 44])
    for a, b in ("AB", "CD"):
        assert rows[a]["targets_sha256"] == rows[b]["targets_sha256"]
        assert rows[b]["reasons"]["unchanged_lot"] > 0
        assert rows[a]["orders_sha256"] != rows[b]["orders_sha256"]
    assert rows["A"]["targets_sha256"] != rows["D"]["targets_sha256"]
    phase = {"accounts": {"base": rows}}
    result = study.diagnostics(phase, "base", records, baskets, grid)
    assert result["pairs"]["AD"]["holdings"]["common"] == 0
    assert result["pairs"]["AB"]["holdings"]["common"] == 8*(len(DAYS)-1)
