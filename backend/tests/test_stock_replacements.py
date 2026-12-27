from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import TargetWeightSignal
from scripts.research import (
    compare_stock_replacements as replacements,
    stock_mix_attribution as mix,
)
from scripts.research.dynamic_stock_universe import SelectionPath
from scripts.research.stock_exposure_attribution import HoldingLegs, Session, linked_effects

DAYS = [date(2025, 1, 1) + timedelta(days=i) for i in range(22)]


def test_replacements_use_only_complete_history_through_signal_close(monkeypatch):
    day = DAYS[20]
    monkeypatch.setattr(replacements.risk, "CANDIDATE", SimpleNamespace(top_n=2))
    ranking = ["A.SH", "B.BJ", "C.SH", "D.SZ"]
    monkeypatch.setattr(replacements, "rank_day", lambda *a: SimpleNamespace(ranked=ranking))
    windows = [SimpleNamespace(specs=["factor"], dates=[day])]

    def path(names):
        signals = [TargetWeightSignal(day, s, D(".5")) for s in names]
        return SelectionPath(signals=signals), windows, []

    paths = {"candidate": path(ranking[:2]), "sh_sz": path(["A.SH", "C.SH"])}
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE label_bars AS
            SELECT symbol, DATE '2025-01-01' + i::INT AS trade_date, 1 AS segment, i AS seq,
                (CASE WHEN symbol='D.SZ' AND i=20 THEN 110 ELSE 100 END)::DECIMAL(12,2)
                    AS adjusted_open
            FROM range(22) t(i) CROSS JOIN (VALUES ('C.SH'),('D.SZ')) names(symbol);
            CREATE TABLE panel AS
            SELECT symbol, trade_date, seq,
                (CASE WHEN symbol='D.SZ' AND seq=20 THEN 121 ELSE 100 END)::DECIMAL(12,2)
                    AS close FROM label_bars
        """)
        trials, evidence = replacements.replacement_paths(con, DAYS, paths)
        assert mix.rosters(trials["strong"][0].signals)[day] == {"A.SH", "D.SZ"}
        assert mix.rosters(trials["reverse"][0].signals)[day] == {"A.SH", "C.SH"}
        assert evidence[0]["scores"]["D.SZ"]["score"] == D(".1")
        con.execute("UPDATE panel SET close=1 WHERE seq=21")
        assert replacements.replacement_paths(con, DAYS, paths)[1] == evidence
        con.execute("UPDATE label_bars SET segment=2 WHERE symbol='D.SZ' AND seq=1")
        trials, evidence = replacements.replacement_paths(con, DAYS, paths)
        assert evidence[0]["fallback"] == "missing_history"
        assert all(mix.rosters(t[0].signals)[day] == {"A.SH", "C.SH"} for t in trials.values())


def test_reserve_keeps_rank_order_for_ties_and_short_lists():
    names = ["D.SZ", "C.SH"]
    scores = {s: {"score": D(0)} for s in names}
    assert replacements.choose(names, 1, scores) == (names[:1], names[:1], None)
    assert replacements.choose(names, 2, scores) == (names, names, "insufficient_reserve")
    with pytest.raises(ValueError, match="invalid reserve"):
        replacements.choose(names * 2, 2, scores)


def test_mix_assigns_overnight_to_prior_target_and_reconciles_each_leg():
    def account(first, second, profit):
        zero, capital = D(), D(100)
        legs = [
            Session(DAYS[0], capital, capital, zero, zero, zero, zero, zero, zero),
            Session(DAYS[1], capital, capital, zero, zero, capital, zero, zero, zero),
            Session(
                DAYS[2], capital, capital + 2 * profit, capital, profit, capital, profit, zero, zero
            ),
        ]
        holdings = {
            DAYS[0]: {},
            DAYS[1]: {first: HoldingLegs(zero, zero, capital, zero)},
            DAYS[2]: {
                first: HoldingLegs(capital, profit, zero, zero),
                second: HoldingLegs(zero, zero, capital, profit),
            },
        }
        signals = [
            TargetWeightSignal(DAYS[0], first, D(1)),
            TargetWeightSignal(DAYS[1], second, D(1)),
        ]
        return dict(legs=legs, symbol_legs=holdings), signals

    left, a = account("A", "C", D())
    right, b = account("B", "D", D(2))
    effects = linked_effects(left["legs"], right["legs"])
    report = mix.explain(left, right, a, b, effects, details=True)
    assert report["by_signal"] == [
        dict(signal=DAYS[0], overnight=D(".02"), intraday=0, mix=D(".02")),
        dict(signal=DAYS[1], overnight=0, intraday=D(".02"), mix=D(".02")),
    ]
    assert sum(row["mix"] for row in report["by_symbol"].values()) == effects["mix"]
    assert set(report["by_role"]) == {"base_only", "trial_only"}
    right["symbol_legs"][DAYS[2]].pop("B")
    with pytest.raises(ValueError, match="unreconciled symbol"):
        mix.explain(left, right, a, b, effects)
