from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import numpy as np
import pytest

from app.factors.rank_ic import rank_information_coefficient
from app.strategies import FactorScoreSpec
from scripts.research import diagnose_stock_factors as diag, stock_factor_statistics as stats

D = Decimal
DAYS = [date(2024, 1, 1) + timedelta(days=i) for i in range(121)]


def test_rerank_on_each_common_sample_with_decimal_ties_and_nulls():
    x = [D("1.00000000000000001"), D(1), None, D(3), D(1), D(8)]
    y = [D(2), D(1), D(9), D(1), D(3), None]

    def present(values):
        return {str(i): v for i, v in enumerate(values) if v is not None}

    actual = stats.rank_ic(stats.codes(x), stats.codes(y))
    expected = rank_information_coefficient(present(x), present(y))
    assert abs(actual - expected) < D("1e-25")
    assert stats.rank_ic(stats.codes([D(1)] * len(y)), stats.codes(y)) is None
    assert stats.rank_ic(stats.codes([None]), stats.codes([None])) is None
    assert stats.stats([D(1) / 7] * 37)["ir"] is None
    assert stats.stats([None])["mean"] is None


def test_membership_is_fixed_before_missing_labels_and_all_ties_stay_together():
    symbols = list(range(25))
    x = stats.codes([0] * 10 + list(range(1, 16)))
    positions = stats.portfolio(symbols, x, True)
    _, buckets, _, picks = positions
    assert not len(buckets[1]) and list(buckets[0]) == list(range(10))
    assert picks == set(range(5)) | set(range(10, 25))
    rows = stats.group_returns(positions, [D(i) for i in range(24)] + [None])
    assert rows[-1]["observed"] == 19 and rows[-1]["n"] == 20
    assert rows[-2] == dict(n=5, observed=4, gross=D("21.5"))
    assert stats.summarize_groups([rows])["complete_top_excess"]["n"] == 0
    assert stats.portfolio(symbols, x, False)[-1] == set(range(20))
    assert not stats.portfolio([], stats.codes([]), True)[-1]


def test_matched_sample_and_frozen_direction_are_separate_from_raw_ic():
    x = stats.codes([1, 2, 3, 4])
    labels = {k: [D(i) for i in (1, 2, 3, 0)] for k in stats.PAIRED}
    labels["open20"] = [D(1), D(2), D(3), None]
    targets = {k: stats.codes(values) for k, values in labels.items()}
    row, _ = stats.observe(list("ABCD"), x, False, labels, targets, None)
    assert row["matched"]["c1"] == row["matched"]["open20"] == -1
    assert row["ic"]["c1"] != -1
    assert row["pairs"]["open20"] == 3 and row["n"] == 4
    assert all(v is None for v in row["changes"].values())


def test_industry_gram_uses_unbounded_products_for_large_groups():
    n = 100_000
    matrix = stats.ranks(np.arange(n))[:, None]
    industry = np.repeat([0, 1], n // 2)
    gram = stats.industry_gram(matrix, industry)
    assert gram[0][0] == n * ((n // 2) ** 2 - 1) // 3


def test_tail_drawdowns_never_compound_across_breaks_or_missing_groups():
    def row(value, reset=False):
        return dict(
            changes={"q5": None if reset else D(".5")},
            groups=[{"gross": value}] * 7,
        )

    loss = D("-.1")
    assert stats.endpoint_drawdown([row(None)], "q5") is None
    assert stats.endpoint_drawdown([row(loss), row(loss)], "q5") == D("-.19")
    broken = [row(loss), row(loss, reset=True), row(None), row(loss)]
    assert stats.endpoint_drawdown(broken, "q5") == loss
    x = stats.codes(list(range(25)))
    first, picks = stats.observe(list(range(25)), x, True, {}, {}, None)
    second, _ = stats.observe(list(range(25)), x, False, {}, {}, picks)
    assert first["changes"]["q5"] is None
    assert second["changes"] == dict(q1=1, q5=1, top20=D(".25"))


def test_partial_rank_controls_remove_industry_and_collinear_style():
    industry = stats.codes(["x"] * 4 + ["y"] * 4)
    style = stats.codes([1, 3, 2, 4] * 2)
    features = dict.fromkeys(stats.STYLE, style)
    features.update(sector=industry, proxy=style, signal=stats.codes(list(range(8))))
    y = stats.codes(list(range(8)))
    values = stats.partial_ics(features, y, industry, style)["values"]
    assert values["sector"]["raw"] > 0 and values["sector"]["industry"] is None
    assert values["proxy"]["industry"] > 0 and values["proxy"]["style"] is None
    assert values["signal"]["size"] == 1
    assert stats.partial_ics(features, y, industry, stats.codes([None] * 8)) is None


def test_market_cap_requires_same_day_exact_raw_close_and_evidence():
    caps = {
        (DAYS[0], "A"): (10, 100, "x", "t"),
        (DAYS[1], "B"): (10, 100, "x", "t"),
        (DAYS[0], "C"): (11, 100, "x", "t"),
        (DAYS[0], "D"): (10, 100, "", "t"),
    }
    size, counts = diag.match_caps([(s, None, 10) for s in "ABCD"], DAYS[0], caps)
    assert size.tolist() == [0, -1, -1, -1]
    assert counts == dict(matched=1, price_mismatch=1, missing=1, missing_source=1)


def test_maturity_and_open_to_open_return_use_exact_sessions():
    closes = [D(121)] * 5
    labels = diag.forward_returns(D(100), closes, D(110), D(132), 20)
    assert labels == dict(
        c1=D(".21"), c5=D(".21"), c10=D(".21"), c20=D(".21"), overnight=D(".1"), intraday=D(".1")
    )
    assert diag.forward_returns(D(100), closes, D(110), D(132), 21)["open20"] == D(".2")
    assert diag.forward_returns(D(100), closes, D(110), D(132), 0) == {}


def test_adjusted_open_gap_and_industry_half_open_interval():
    with duckdb.connect() as con:
        factors = ", ".join("1 AS " + name for name in diag.KNOWN_FACTORS)
        con.execute(f"""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE TABLE control.market.security_industry_history AS
              SELECT 'A' AS symbol, DATE '2023-01-01' AS effective_from,
                     DATE '2024-01-01' AS effective_to, 'old' AS industry
              UNION ALL SELECT 'A', DATE '2024-01-01', NULL, 'new';
            CREATE SCHEMA market;
            CREATE TABLE panel AS
              SELECT symbol, i AS seq, DATE '2024-01-01'+i::INT AS trade_date,
                     100::DECIMAL(12,4) AS close, {factors}
              FROM range(62) d(i) CROSS JOIN (VALUES ('A'),('B'),('C')) s(symbol)
              WHERE NOT ((i=5 AND symbol='B') OR (i=1 AND symbol='C'));
            CREATE TABLE adjustments AS SELECT 'A' AS symbol, DATE '2024-01-02' AS effective,
              2::DECIMAL(24,14) AS multiplier;
            CREATE TABLE market.daily_bar AS SELECT symbol, trade_date,
              CASE WHEN seq=1 THEN 50 WHEN seq=21 THEN 60 ELSE 100 END AS open,
              close, 'trusted' AS quality_status, false AS is_suspect, false AS is_suspended,
              'none' AS adjust_type, 'stock' AS security_type, 1 AS volume, 1 AS amount FROM panel;
        """)
        diag.prepare_marks(con, DAYS[:1], [DAYS[1], DAYS[21]])
        symbols, _, labels, sectors, _, _ = diag.cross_section(con, DAYS[0], 61, {})
        assert symbols == list("ABC") and sectors.tolist() == [0, -1, -1]
        assert labels["overnight"] == [0, D("-0.5"), None]
        assert labels["c1"] == [0, 0, None]
        assert labels["c5"] == labels["c60"] == [0, None, None]
        assert labels["open20"] == [D(".2"), None, None]
        con.execute("UPDATE control.market.security_industry_history SET effective_to=NULL")
        with pytest.raises(ValueError, match="ambiguous industry"):
            diag.cross_section(con, DAYS[0], 61, {})


def test_selection_stops_before_last_training_close_and_exits_on_shortfall():
    names = ["momentum_20", "volatility_20", "liquidity_20"]
    candidates = [FactorScoreSpec(name, diag.VERSION) for name in names]
    evidence = {name: {d: D("-.1") - D(i % 2) / 100 for i, d in enumerate(DAYS)} for name in names}
    specs, original = diag.frozen_selection(candidates, evidence, DAYS[:120])
    assert len(specs) == 3 and all(not s.higher_is_better for s in specs)
    evidence[names[0]].update({DAYS[119]: D(1), DAYS[120]: D(1)})
    assert diag.frozen_selection(candidates, evidence, DAYS[:120])[1] == original
    evidence[names[0]] = {}
    empty, info = diag.frozen_selection(candidates, evidence, DAYS[:120])
    assert not empty and info["gate"] == "exit"
    with pytest.raises(ValueError, match="no training"):
        diag.frozen_selection(candidates, dict.fromkeys(names, {}), DAYS[:120])


def test_exit_resets_picks_and_hides_selected_factor_rows():
    symbols = list(range(25))
    features = {k: stats.codes(symbols) for k in stats.STYLE}
    labels = {k: [D(i) for i in symbols] for k in stats.PAIRED}
    section = symbols, features, labels, stats.codes([1] * 25), stats.codes([None] * 25), {}
    ranking = SimpleNamespace(scores={i: -i for i in symbols}, ranked=symbols)
    specs = [FactorScoreSpec("beta_60", diag.VERSION, higher_is_better=False)]
    active, picks = diag.diagnose_day(section, ranking, specs, {})
    assert active["factors"]["composite"]["ic"]["open20"] == -1
    assert active["factors"]["selected/beta_60"]["ic"]["open20"] == -1
    assert active["factors"]["beta_60"]["ic"]["open20"] == 1
    exit_day, picks = diag.diagnose_day(section, None, [], picks)
    assert set(picks) == set(features) == set(exit_day["factors"])
    restarted, _ = diag.diagnose_day(section, ranking, specs, picks)
    assert restarted["factors"]["composite"]["changes"]["top20"] is None
    summary = stats.summarize([active, exit_day, restarted])
    assert summary["active"] == 2 and summary["decisions"] == 3
    assert summary["factors"]["composite"]["ic"]["open20"]["n"] == 2
    assert summary["controls"]["industry_style"]["factors"]["composite"]["raw"]["n"] == 2
